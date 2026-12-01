import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

API_BASE = "https://api.render.com/v1"
DATA_FILE = Path("data.json")

JST = timezone(timedelta(hours=9))

# 1時間単位でメトリクスを取得
RESOLUTION_SECONDS = 3600


def iso_utc(dt):
    return dt.astimezone(timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def api_get(path, params, api_key):
    query = urllib.parse.urlencode(params, doseq=True)
    url = API_BASE + path

    if query:
        url += "?" + query

    request = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json",
        },
    )

    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.load(response)

    except urllib.error.HTTPError as error:
        # APIキーやレスポンス本文はログに出さない
        raise RuntimeError(
            f"Render API HTTP {error.code}"
        ) from error

    except urllib.error.URLError as error:
        raise RuntimeError(
            "Render APIへの接続に失敗しました"
        ) from error


def fetch_services(api_key):
    services = []
    cursor = None
    seen_cursors = set()

    while True:
        params = {"limit": 100}

        if cursor:
            params["cursor"] = cursor

        items = api_get("/services", params, api_key)

        if not isinstance(items, list):
            raise ValueError(
                "サービス一覧が想定外の形式です"
            )

        for item in items:
            service = item.get("service", {})

            if not service.get("id"):
                continue

            services.append({
                "id": service["id"],
                "name": service.get("name") or "名前なし",
                "type": service.get("type") or "不明",
                "suspended": service.get("suspended"),
            })

        if len(items) < 100:
            break

        next_cursor = items[-1].get("cursor")

        if not next_cursor:
            raise ValueError(
                "次ページのカーソルがありません"
            )

        if next_cursor in seen_cursors:
            raise ValueError(
                "ページネーションのカーソルが重複しました"
            )

        seen_cursors.add(next_cursor)
        cursor = next_cursor

    return sorted(
        services,
        key=lambda service: service["name"].lower()
    )


def fetch_metric(metric, service_id, start, end, api_key):
    result = api_get(
        f"/metrics/{metric}",
        {
            "resource": service_id,
            "startTime": iso_utc(start),
            "endTime": iso_utc(end),
            "resolutionSeconds": RESOLUTION_SECONDS,
        },
        api_key,
    )

    if not isinstance(result, list):
        raise ValueError(
            f"{metric} の結果が想定外の形式です"
        )

    for series in result:
        if not isinstance(series, dict):
            raise ValueError(
                f"{metric} の系列が想定外の形式です"
            )

        if not isinstance(series.get("values"), list):
            raise ValueError(
                f"{metric} の values が想定外の形式です"
            )

    return result


def main():
    api_key = os.environ.get("RENDER_API_KEY")

    if not api_key:
        raise RuntimeError(
            "RENDER_API_KEY が設定されていません"
        )

    end = datetime.now(timezone.utc)

    # 日本時間の今月1日 00:00
    now_jst = end.astimezone(JST)
    start = now_jst.replace(
        day=1,
        hour=0,
        minute=0,
        second=0,
        microsecond=0,
    )

    print(f"取得開始: {iso_utc(start)}")
    print(f"取得終了: {iso_utc(end)}")

    # 一覧取得に失敗した場合は既存データを上書きしない
    services = fetch_services(api_key)

    results = []

    for service in services:
        print(f"取得中: {service['name']}")

        result = {
            **service,
            "bandwidth_status": "error",
            "bandwidth": [],
            "instance_count_status": "not_applicable",
            "instance_count": [],
        }

        # 通信量
        try:
            result["bandwidth"] = fetch_metric(
                "bandwidth",
                service["id"],
                start,
                end,
                api_key,
            )
            result["bandwidth_status"] = "ok"

        except Exception as error:
            print(
                f"通信量の取得に失敗: {service['name']} "
                f"({type(error).__name__}: {error})",
                file=sys.stderr,
            )

        # インスタンス数はWeb Serviceだけ試す
        if service["type"] == "web_service":
            try:
                result["instance_count"] = fetch_metric(
                    "instance-count",
                    service["id"],
                    start,
                    end,
                    api_key,
                )
                result["instance_count_status"] = "ok"

            except Exception as error:
                print(
                    f"インスタンス数の取得に失敗: "
                    f"{service['name']} "
                    f"({type(error).__name__}: {error})",
                    file=sys.stderr,
                )
                result["instance_count_status"] = "error"

        results.append(result)

    data = {
        "generated_at": iso_utc(end),
        "period_start": iso_utc(start),
        "period_end": iso_utc(end),
        "period_timezone": "Asia/Tokyo",
        "resolution_seconds": RESOLUTION_SECONDS,
        "services": results,
    }

    # 書き込み途中で壊れないよう一時ファイルを経由
    temporary_file = DATA_FILE.with_suffix(".json.tmp")

    temporary_file.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    temporary_file.replace(DATA_FILE)

    bandwidth_errors = sum(
        service["bandwidth_status"] == "error"
        for service in results
    )

    instance_errors = sum(
        service["instance_count_status"] == "error"
        for service in results
    )

    print(f"サービス数: {len(results)}")
    print(f"通信量の取得エラー: {bandwidth_errors}")
    print(f"インスタンス数の取得エラー: {instance_errors}")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(
            f"収集に失敗しました: "
            f"{type(error).__name__}: {error}",
            file=sys.stderr,
        )
        sys.exit(1)
