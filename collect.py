import json
import math
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

API_BASE = "https://api.render.com/v1"
DATA_FILE = Path("data.json")
JST = timezone(timedelta(hours=9))


def iso_utc(value):
    return value.astimezone(timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def api_get(path, params, api_key):
    query = urllib.parse.urlencode(params, doseq=True)
    url = f"{API_BASE}{path}?{query}"

    request = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json",
        },
    )

    for attempt in range(3):
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                return json.load(response)

        except urllib.error.HTTPError as error:
            code = error.code
            error.close()

            if code in (429, 500, 502, 503, 504) and attempt < 2:
                time.sleep(5 * (attempt + 1))
                continue

            raise RuntimeError(f"Render API HTTP {code}") from None

        except urllib.error.URLError:
            if attempt < 2:
                time.sleep(5 * (attempt + 1))
                continue

            raise RuntimeError("Render APIへの接続に失敗") from None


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
            raise ValueError("サービス一覧が配列ではありません")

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

        if not next_cursor or next_cursor in seen_cursors:
            raise ValueError("サービス一覧のページネーションに失敗")

        seen_cursors.add(next_cursor)
        cursor = next_cursor

    return sorted(
        services,
        key=lambda service: service["name"].lower(),
    )


def fetch_metric(metric, service_id, start, end, resolution, api_key):
    result = api_get(
        f"/metrics/{metric}",
        {
            "resource": service_id,
            "startTime": iso_utc(start),
            "endTime": iso_utc(end),
            "resolutionSeconds": resolution,
        },
        api_key,
    )

    if not isinstance(result, list):
        raise ValueError(f"{metric} の結果が配列ではありません")

    for series in result:
        if not isinstance(series, dict):
            raise ValueError(f"{metric} の系列が不正です")

        if not isinstance(series.get("values"), list):
            raise ValueError(
                f"{metric} の values が配列ではありません"
            )

    return result


def estimate_instance_minutes(service_id, start, end, api_key):
    """
    メモリの観測点を、インスタンスIDと分で重複除去する。
    1点＝1インスタンス分と仮定した推定値。
    今日の観測点はタイムライン用にも保存する。
    """
    observed = set()
    failed_chunks = 0
    skipped_series = 0
    skipped_points = 0

    chunk_start = start

    while chunk_start < end:
        chunk_end = min(chunk_start + timedelta(days=1), end)

        try:
            series_list = fetch_metric(
                "memory",
                service_id,
                chunk_start,
                chunk_end,
                60,
                api_key,
            )

            for series in series_list:
                labels = series.get("labels")
                values = series.get("values")

                if not isinstance(labels, list):
                    skipped_series += 1
                    continue

                instance_id = next(
                    (
                        label.get("value")
                        for label in labels
                        if isinstance(label, dict)
                        and label.get("field") == "instance"
                        and isinstance(label.get("value"), str)
                        and label.get("value")
                    ),
                    None,
                )

                if not instance_id:
                    skipped_series += 1
                    continue

                for point in values:
                    if not isinstance(point, dict):
                        skipped_points += 1
                        continue

                    value = point.get("value")
                    timestamp = point.get("timestamp")

                    if (
                        isinstance(value, bool)
                        or not isinstance(value, (int, float))
                        or not math.isfinite(value)
                        or not isinstance(timestamp, str)
                    ):
                        skipped_points += 1
                        continue

                    try:
                        dt = datetime.fromisoformat(
                            timestamp.replace("Z", "+00:00")
                        )

                        if dt.tzinfo is None:
                            raise ValueError("タイムゾーンなし")

                        dt = dt.astimezone(timezone.utc)

                    except ValueError:
                        skipped_points += 1
                        continue

                    if not (start <= dt < end):
                        continue

                    minute = dt.replace(second=0, microsecond=0)
                    observed.add((instance_id, minute))

        except Exception as error:
            failed_chunks += 1

            print(
                f"メモリ取得失敗: {service_id} "
                f"{iso_utc(chunk_start)} ～ {iso_utc(chunk_end)} "
                f"({type(error).__name__}: {error})",
                file=sys.stderr,
            )

        chunk_start = chunk_end

    if failed_chunks or skipped_series or skipped_points:
        status = "partial"
    elif observed:
        status = "ok"
    else:
        status = "empty"

    # 取得終了時刻の日付を「今日」とする
    today_start = end.astimezone(JST).replace(
        hour=0,
        minute=0,
        second=0,
        microsecond=0,
    ).astimezone(timezone.utc)

    today_instances = {}

    for instance_id, minute in observed:
        if today_start <= minute < end:
            today_instances.setdefault(instance_id, []).append(
                iso_utc(minute)
            )

    today_observations = [
        {
            "instance_id": instance_id,
            "minutes": sorted(minutes),
        }
        for instance_id, minutes in sorted(today_instances.items())
    ]

    return {
        "status": status,
        "minutes": len(observed),
        "instance_count": len({
            instance_id for instance_id, _ in observed
        }),
        "failed_chunks": failed_chunks,
        "skipped_series": skipped_series,
        "skipped_points": skipped_points,
        "today_observations": today_observations,
    }


def main():
    api_key = os.environ.get("RENDER_API_KEY")

    if not api_key:
        raise RuntimeError("RENDER_API_KEY が設定されていません")

    end = datetime.now(timezone.utc)

    # 日本時間の今月1日 00:00
    start = end.astimezone(JST).replace(
        day=1,
        hour=0,
        minute=0,
        second=0,
        microsecond=0,
    ).astimezone(timezone.utc)

    print(f"取得開始: {iso_utc(start)}")
    print(f"取得終了: {iso_utc(end)}")

    # 一覧取得に失敗したら既存のdata.jsonを残す
    services = fetch_services(api_key)
    results = []

    for service in services:
        print(f"取得中: {service['name']}", flush=True)

        result = {
            **service,
            "bandwidth_status": "error",
            "bandwidth": [],
            "instance_hours_estimate": {
                "status": "not_applicable",
                "minutes": 0,
                "instance_count": 0,
                "today_observations": [],
            },
        }

        # 通信量は1時間粒度
        try:
            result["bandwidth"] = fetch_metric(
                "bandwidth",
                service["id"],
                start,
                end,
                3600,
                api_key,
            )
            result["bandwidth_status"] = "ok"

        except Exception as error:
            print(
                f"通信量取得失敗: {service['name']} "
                f"({type(error).__name__}: {error})",
                file=sys.stderr,
            )

        # Web Serviceはメモリ観測点から稼働時間を推定
        if service["type"] == "web_service":
            try:
                result["instance_hours_estimate"] = (
                    estimate_instance_minutes(
                        service["id"],
                        start,
                        end,
                        api_key,
                    )
                )

            except Exception as error:
                print(
                    f"稼働時間推定失敗: {service['name']} "
                    f"({type(error).__name__}: {error})",
                    file=sys.stderr,
                )

                result["instance_hours_estimate"] = {
                    "status": "error",
                    "minutes": 0,
                    "instance_count": 0,
                    "today_observations": [],
                }

        results.append(result)

    data = {
        "generated_at": iso_utc(end),
        "period_start": iso_utc(start),
        "period_end": iso_utc(end),
        "period_timezone": "Asia/Tokyo",
        "bandwidth_resolution_seconds": 3600,
        "memory_resolution_seconds": 60,
        "services": results,
    }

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

    estimate_issues = sum(
        service["instance_hours_estimate"]["status"]
        in ("partial", "error")
        for service in results
    )

    print(f"サービス数: {len(results)}")
    print(f"通信量取得エラー: {bandwidth_errors}")
    print(f"稼働時間の一部失敗・エラー: {estimate_issues}")


if __name__ == "__main__":
    try:
        main()

    except Exception as error:
        print(
            f"収集失敗: {type(error).__name__}: {error}",
            file=sys.stderr,
        )
        sys.exit(1)
