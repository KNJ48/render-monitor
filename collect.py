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


def estimate_instance_minutes(service_id, month_start, end, api_key):
    """
    今月の推定稼働時間と、過去24時間のタイムラインを収集する。

    今月の推定稼働時間：
      インスタンスIDと分で重複除去し、1点＝1インスタンス分。

    タイムライン：
      過去24時間の各インスタンスの観測分を保存する。
      表示時にサービスごとにまとめる。
    """
    timeline_start = end - timedelta(hours=24)

    # 月初から24時間以内は先月分も取得する。
    fetch_start = min(month_start, timeline_start)

    # 月初と24時間前のそれぞれで区切る。
    # これにより各期間の取得失敗を別々に判断できる。
    boundaries = sorted({
        fetch_start,
        month_start,
        timeline_start,
        end,
    })

    observed_month = set()
    observed_timeline = set()

    month_failed_chunks = 0
    month_skipped_series = 0
    month_skipped_points = 0

    timeline_failed_chunks = 0
    timeline_skipped_series = 0
    timeline_skipped_points = 0

    for range_start, range_end in zip(boundaries, boundaries[1:]):
        if range_start >= range_end:
            continue

        belongs_to_month = range_start >= month_start
        belongs_to_timeline = range_start >= timeline_start

        chunk_start = range_start

        while chunk_start < range_end:
            chunk_end = min(
                chunk_start + timedelta(days=1),
                range_end,
            )

            chunk_skipped_series = 0
            chunk_skipped_points = 0
            chunk_failed = False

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
                        chunk_skipped_series += 1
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
                        chunk_skipped_series += 1
                        continue

                    for point in values:
                        if not isinstance(point, dict):
                            chunk_skipped_points += 1
                            continue

                        value = point.get("value")
                        timestamp = point.get("timestamp")

                        if (
                            isinstance(value, bool)
                            or not isinstance(value, (int, float))
                            or not math.isfinite(value)
                            or not isinstance(timestamp, str)
                        ):
                            chunk_skipped_points += 1
                            continue

                        try:
                            dt = datetime.fromisoformat(
                                timestamp.replace("Z", "+00:00")
                            )

                            if dt.tzinfo is None:
                                raise ValueError("タイムゾーンなし")

                            dt = dt.astimezone(timezone.utc)

                        except ValueError:
                            chunk_skipped_points += 1
                            continue

                        # 隣り合う取得区間の境界で重複しないようにする。
                        if not (chunk_start <= dt < chunk_end):
                            continue

                        minute = dt.replace(second=0, microsecond=0)
                        observation = (instance_id, minute)

                        if belongs_to_month:
                            observed_month.add(observation)

                        if belongs_to_timeline:
                            observed_timeline.add(observation)

            except Exception as error:
                chunk_failed = True

                print(
                    f"メモリ取得失敗: {service_id} "
                    f"{iso_utc(chunk_start)} ～ {iso_utc(chunk_end)} "
                    f"({type(error).__name__}: {error})",
                    file=sys.stderr,
                )

            if belongs_to_month:
                month_failed_chunks += int(chunk_failed)
                month_skipped_series += chunk_skipped_series
                month_skipped_points += chunk_skipped_points

            if belongs_to_timeline:
                timeline_failed_chunks += int(chunk_failed)
                timeline_skipped_series += chunk_skipped_series
                timeline_skipped_points += chunk_skipped_points

            chunk_start = chunk_end

    if (
        month_failed_chunks
        or month_skipped_series
        or month_skipped_points
    ):
        month_status = "partial"
    elif observed_month:
        month_status = "ok"
    else:
        month_status = "empty"

    if (
        timeline_failed_chunks
        or timeline_skipped_series
        or timeline_skipped_points
    ):
        timeline_status = "partial"
    elif observed_timeline:
        timeline_status = "ok"
    else:
        timeline_status = "empty"

    timeline_instances = {}

    for instance_id, minute in observed_timeline:
        timeline_instances.setdefault(instance_id, []).append(
            iso_utc(minute)
        )

    timeline_observations = [
        {
            "instance_id": instance_id,
            "minutes": sorted(minutes),
        }
        for instance_id, minutes in sorted(timeline_instances.items())
    ]

    return {
        "status": month_status,
        "minutes": len(observed_month),
        "instance_count": len({
            instance_id for instance_id, _ in observed_month
        }),
        "failed_chunks": month_failed_chunks,
        "skipped_series": month_skipped_series,
        "skipped_points": month_skipped_points,
        "timeline_status": timeline_status,
        "timeline_failed_chunks": timeline_failed_chunks,
        "timeline_skipped_series": timeline_skipped_series,
        "timeline_skipped_points": timeline_skipped_points,
        "timeline_observations": timeline_observations,
    }


def main():
    api_key = os.environ.get("RENDER_API_KEY")

    if not api_key:
        raise RuntimeError("RENDER_API_KEY が設定されていません")

    # 秒単位にそろえ、保存する時刻と取得範囲を一致させる。
    end = datetime.now(timezone.utc).replace(microsecond=0)

    # 日本時間の今月1日 00:00
    start = end.astimezone(JST).replace(
        day=1,
        hour=0,
        minute=0,
        second=0,
        microsecond=0,
    ).astimezone(timezone.utc)

    timeline_start = end - timedelta(hours=24)

    print(f"今月の取得開始: {iso_utc(start)}")
    print(f"タイムライン開始: {iso_utc(timeline_start)}")
    print(f"取得終了: {iso_utc(end)}")

    # 一覧取得に失敗したら既存のdata.jsonを残す。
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
                "timeline_status": "not_applicable",
                "timeline_observations": [],
            },
        }

        # 通信量は今月分を1時間粒度で取得。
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

        # Web Serviceのメモリ観測を取得。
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
                    "timeline_status": "error",
                    "timeline_observations": [],
                }

        results.append(result)

    data = {
        "generated_at": iso_utc(end),
        "period_start": iso_utc(start),
        "period_end": iso_utc(end),
        "period_timezone": "Asia/Tokyo",
        "timeline_start": iso_utc(timeline_start),
        "timeline_end": iso_utc(end),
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

    timeline_issues = sum(
        service["instance_hours_estimate"]["timeline_status"]
        in ("partial", "error")
        for service in results
    )

    print(f"サービス数: {len(results)}")
    print(f"通信量取得エラー: {bandwidth_errors}")
    print(f"稼働時間の一部失敗・エラー: {estimate_issues}")
    print(f"24時間タイムラインの一部失敗・エラー: {timeline_issues}")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(
            f"収集失敗: {type(error).__name__}: {error}",
            file=sys.stderr,
        )
        sys.exit(1)
