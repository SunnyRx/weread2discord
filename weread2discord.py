import argparse
import os
import random
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import requests

GATEWAY_URL = "https://i.weread.qq.com/api/agent/gateway"
# 微信读书要求每次请求都带上 SKILL 版本号，服务端据此校验更新。
# 官方升级包（upgrade_info.upgrade_url）里的最新版若不是这个值，网关会返回
# upgrade_info 并拒绝请求，需要同步更新此处。
# 可用环境变量 WEREAD_SKILL_VERSION 覆盖，便于不改代码先跟进新版。
SKILL_VERSION = os.environ.get("WEREAD_SKILL_VERSION", "1.0.6")

# 微信读书没有公布固定请求频率；使用保守的顺序调用间隔，并支持环境变量调节。
GATEWAY_REQUEST_INTERVAL_SECONDS = float(
    os.environ.get("WEREAD_REQUEST_INTERVAL_SECONDS", "3"))
GATEWAY_MAX_ATTEMPTS = int(os.environ.get("WEREAD_MAX_ATTEMPTS", "5"))
RATE_LIMIT_INITIAL_BACKOFF_SECONDS = float(
    os.environ.get("WEREAD_RATE_LIMIT_BACKOFF_SECONDS", "60"))
RATE_LIMIT_MAX_BACKOFF_SECONDS = float(
    os.environ.get("WEREAD_RATE_LIMIT_MAX_BACKOFF_SECONDS", "900"))
TRANSIENT_INITIAL_BACKOFF_SECONDS = 5
TRANSIENT_MAX_BACKOFF_SECONDS = 60
_last_gateway_request_at = None

# Discord embed 的 description 上限是 4096 字符
MAX_MEMO_CHARS = 600
MAX_MESSAGE_CHARS = 3800


def _pace_gateway_request():
    """在连续的微信读书 API 请求之间保持最小间隔。"""
    global _last_gateway_request_at
    now = time.monotonic()
    if _last_gateway_request_at is not None:
        elapsed = now - _last_gateway_request_at
        remaining = GATEWAY_REQUEST_INTERVAL_SECONDS - elapsed
        if remaining > 0:
            time.sleep(remaining)
            now = time.monotonic()
    _last_gateway_request_at = now


def _is_rate_limited(status_code, data, response_text=""):
    """识别 HTTP 429 及微信读书网关的 -2014 限流错误。"""
    if status_code == 429:
        return True
    markers = (
        "请求频率超限", "频率超限", "频率限制", "请求过于频繁",
        "rate limit", "too many requests")

    if isinstance(data, dict):
        if str(data.get("errcode", "")) == "-2014":
            return True
        error_messages = [
            data.get("errmsg"), data.get("error_message"), data.get("message")]
        error = data.get("error")
        if isinstance(error, str):
            error_messages.append(error)
        elif isinstance(error, dict):
            error_messages.append(error.get("message"))
        return any(
            isinstance(message, str)
            and any(marker in message.lower() for marker in markers)
            for message in error_messages
        )

    # JSON 已成功解析时不扫描整个正文，避免书名/划线里的关键词被误判。
    # data=None 表示 JSON 解析失败；此时才允许对网关返回的纯文本做关键词匹配。
    if data is None:
        text = response_text.lower()
        return any(marker in text for marker in markers)
    return False


def _retry_after_seconds(response):
    """读取 Retry-After 秒数或 HTTP 日期；没有有效提示时返回 0。"""
    value = response.headers.get("Retry-After")
    if not value:
        return 0
    try:
        return max(0, float(value))
    except ValueError:
        try:
            retry_at = parsedate_to_datetime(value)
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=timezone.utc)
            return max(0, (retry_at - datetime.now(timezone.utc)).total_seconds())
        except (TypeError, ValueError, OverflowError):
            return 0


def call_gateway(api_key, api_name, **params):
    """调用微信读书 Agent API 网关，限流时指数退避后重试。"""
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    body = {"api_name": api_name, "skill_version": SKILL_VERSION, **params}
    last_error = "未知错误"

    for attempt in range(1, GATEWAY_MAX_ATTEMPTS + 1):
        _pace_gateway_request()
        try:
            r = requests.post(GATEWAY_URL, json=body, headers=headers, timeout=30)
            if r.status_code == 401:
                # 鉴权失败重试也不会成功，直接报配置错误
                raise RuntimeError(
                    f"微信读书 API 鉴权失败（{r.text[:200]}），请检查 API Key 是否正确。")

            try:
                data = r.json()
            except ValueError:
                data = None

            rate_limited = _is_rate_limited(r.status_code, data, r.text)
            if rate_limited:
                # 先按错误内容判断限流，即使网关以 HTTP 200 或非 JSON 返回提示。
                last_error = f"HTTP {r.status_code}：{r.text[:200]}"
                retryable = True
                retry_after = _retry_after_seconds(r)
            elif r.ok:
                has_payload = isinstance(data, dict) and any(
                    key not in {"message", "errmsg"} for key in data)
                if not isinstance(data, dict) or not data or (
                        "errcode" not in data and not has_payload):
                    last_error = (
                        f"HTTP {r.status_code}：响应不是有效的 API JSON 对象 "
                        f"（{r.text[:200]}）")
                    # 例如代理/网关偶发返回 HTML；按暂时性错误退避，不误报成功。
                    retryable = True
                    retry_after = 0
                elif data.get("upgrade_info"):
                    raise RuntimeError(
                        f"微信读书 skill 需要升级：{data['upgrade_info']}")
                # 成功响应可能不带 errcode 字段（数据平铺在顶层），缺省按 0 处理
                elif data.get("errcode", 0) == 0:
                    return data
                else:
                    last_error = (
                        f"errcode {data.get('errcode')}："
                        f"{data.get('errmsg') or str(data)[:200]}")
                    retryable = False
                    retry_after = 0
            else:
                last_error = f"HTTP {r.status_code}：{r.text[:200]}"
                # 重试网络超时类客户端错误及所有 5xx；其他状态码快速失败。
                retryable = (
                    r.status_code in (408, 425)
                    or 500 <= r.status_code < 600)
                retry_after = 0

            if not retryable:
                raise RuntimeError(f"调用 {api_name} 失败，不重试：{last_error}")
        except requests.RequestException as err:
            last_error = str(err)
            rate_limited = False
            retry_after = 0
        except RuntimeError:
            raise

        print(f"调用 {api_name} 失败（第 {attempt}/{GATEWAY_MAX_ATTEMPTS} 次）：{last_error}")
        if attempt >= GATEWAY_MAX_ATTEMPTS:
            break

        if rate_limited:
            exponential = min(
                RATE_LIMIT_INITIAL_BACKOFF_SECONDS * (2 ** (attempt - 1)),
                RATE_LIMIT_MAX_BACKOFF_SECONDS,
            )
            delay = max(exponential, retry_after)
            # 少量随机抖动，避免固定间隔再次集中请求；Retry-After 始终作为最短等待时间。
            jitter = random.uniform(0, min(10, exponential * 0.1))
            delay = max(retry_after, delay + jitter)
            print(f"检测到微信读书限流，将等待 {delay:.0f} 秒后重试。")
        else:
            delay = min(
                TRANSIENT_INITIAL_BACKOFF_SECONDS * (2 ** (attempt - 1)),
                TRANSIENT_MAX_BACKOFF_SECONDS,
            )
            delay += random.uniform(0, min(5, delay * 0.1))
            print(f"暂时性请求错误，将等待 {delay:.0f} 秒后重试。")
        time.sleep(delay)

    raise RuntimeError(
        f"调用 {api_name} 连续 {GATEWAY_MAX_ATTEMPTS} 次失败，已放弃：{last_error}")


def get_notebooklist(api_key):
    """获取笔记本列表，按 lastSort 游标翻页取全"""
    books = []
    last_sort = None
    while True:
        params = {"count": 20}
        if last_sort is not None:
            params["lastSort"] = last_sort
        data = call_gateway(api_key, "/user/notebooks", **params)
        page = data.get("books", [])
        books.extend(page)
        if data.get("hasMore") != 1 or not page:
            break
        last_sort = page[-1].get("sort")
        if last_sort is None:
            break
    books.sort(key=lambda x: x.get("sort", 0))
    return books


def get_bookmark_list(api_key, bookId):
    """获取我在一本书里的划线"""
    data = call_gateway(api_key, "/book/bookmarklist", bookId=bookId)
    return data.get("updated", [])


def get_review_list(api_key, bookId):
    """获取我在一本书里的笔记，按 synckey 翻页取全"""
    reviews = []
    synckey = 0
    while True:
        data = call_gateway(api_key, "/review/list/mine",
                            bookid=bookId, synckey=synckey, count=100)
        page = data.get("reviews", [])
        reviews.extend(page)
        next_synckey = data.get("synckey", synckey)
        if data.get("hasMore") != 1 or not page or next_synckey == synckey:
            break
        synckey = next_synckey
    return reviews


def highlight_emoji(item):
    # 直线 style=0，背景颜色是 1，波浪线是 2；带 reviewId 说明是笔记
    if item.get("reviewId") is not None:
        return "✍️"
    if item.get("style") == 0:
        return "💡"
    if item.get("style") == 1:
        return "⭐"
    return "🌟"


def collect_memos(api_key, books):
    """把所有书的划线和笔记摊平成（书名， 引用原文， 作者， 正文）元组"""
    memos = []
    for i, notebook in enumerate(books, start=1):
        book = notebook.get("book", {})
        title = book.get("title")
        author = book.get("author")
        bookId = book.get("bookId")
        print(f"正在同步 {title}，一共 {len(books)} 本，当前是第 {i} 本。")
        for item in get_bookmark_list(api_key, bookId):
            markText = item.get("markText")
            if not markText:
                continue
            memos.append(
                (title, None, author, f"{highlight_emoji(item)} {markText}"))
        for item in get_review_list(api_key, bookId):
            review = item.get("review", {})
            content = review.get("content")
            if not content:
                continue
            abstract = review.get("abstract")
            memos.append(
                (title, abstract or None, author, f"✍️ {content}"))
    return memos


def build_message(memos):
    count = 5
    picked = random.sample(memos, k=min(count, len(memos)))
    body = ""
    used = 0
    for title, quote_text, author, text in picked:
        memo = text if len(text) <= MAX_MEMO_CHARS else text[:MAX_MEMO_CHARS] + "…"
        if quote_text:
            quote = quote_text if len(quote_text) <= MAX_MEMO_CHARS else quote_text[:MAX_MEMO_CHARS] + "…"
            memo += f"\n> {quote}"
        memo += f"\n—— 《{title}》（{author}）\n\n"
        if len(body) + len(memo) > MAX_MESSAGE_CHARS:
            break
        body += memo
        used += 1
    return f"主人，早上好！\n 以下是今天为您挑选的 {used} 条读书笔记：\n\n{body}"


def send_to_discord(webhook_url, memos):
    message = build_message(memos)
    embed = {
        "title": "我的读书笔记随选",
        "description": message,
        "color": 2763306
    }
    response = requests.post(
        webhook_url, json={"content": "", "embeds": [embed]}, timeout=30)
    response.raise_for_status()
    print("Payload delivered successfully, code {}.".format(
        response.status_code))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("weread_api_key")
    parser.add_argument("discord_webhook_url")
    options = parser.parse_args()

    if not options.weread_api_key.startswith("wrk-"):
        print("警告：微信读书 API Key 通常以 wrk- 开头，请确认是否复制完整。")

    books = get_notebooklist(options.weread_api_key)
    memos = collect_memos(options.weread_api_key, books)
    if not memos:
        print("没有获取到任何划线或笔记。")
    else:
        send_to_discord(options.discord_webhook_url, memos)
