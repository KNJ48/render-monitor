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
UTC = timezone.utc
JST = timezone(timedelta(hours=9))


def iso_utc(value):
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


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

        except (urllib.error.URLError, TimeoutError):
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
            if not isinstance(item, dict):
                continue

            service = item.get("service")

            if not isinstance(service, dict) or not service.get("id"):
                continue

            services.append({
                "id": service["id"],
                "name": service.get("name") or "名前なし",
                "type": service.get("type") or "不明",
                "suspended": service.get("suspended"),
            })

        if len(items) < 100:
            break

        last_item = items[-1]

        if not isinstance(last_item, dict):
            raise ValueError("サービス一覧のページネーションに失敗")

        next_cursor = last_item.get("cursor")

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
            raise ValueError(f"{metric} の values が配列ではありません")

    return result


def estimate_instance_minutes(service_id, month_start, end, api_key):
    """
    今月の推定稼働時間と、過去24時間の観測データを取得する。

    今月の推定稼働時間：
      インスタンスIDと分で重複除去し、
      1観測点＝1インスタンス分として計算する。

    過去24時間：
      インスタンス別の観測分を保存し、
      ブラウザ側でサービスごとにまとめる。
    """
    timeline_start = end - timedelta(hours=24)
    fetch_start = min(month_start, timeline_start)

    # 月初と24時間前で区切り、各期間の失敗を別々に記録する。
    boundaries = sorted({
        fetch_start,
        month_start,
        timeline_start,
        end,
    })

    month_observed = set()
    timeline_observed = set()

    month_failed = 0
    month_skipped = 0
    timeline_failed = 0
    timeline_skipped = 0

    for range_start, range_end in zip(boundaries, boundaries[1:]):
        if range_start >= range_end:
            continue

        in_month = range_start >= month_start
        in_timeline = range_start >= timeline_start

        chunk_start = range_start

        while chunk_start < range_end:
            chunk_end = min(
                chunk_start + timedelta(days=1),
                range_end,
            )

            failed = False
            skipped = 0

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
                        skipped += 1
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
                        skipped += 1
                        continue

                    for point in values:
                        if not isinstance(point, dict):
                            skipped += 1
                            continue

                        value = point.get("value")
                        timestamp = point.get("timestamp")

                        if (
                            isinstance(value, bool)
                            or not isinstance(value, (int, float))
                            or not math.isfinite(value)
                            or not isinstance(timestamp, str)
                        ):
                            skipped += 1
                            continue

                        try:
                            dt = datetime.fromisoformat(
                                timestamp.replace("Z", "+00:00")
                            )

                            if dt.tzinfo is None:
                                raise ValueError("タイムゾーンなし")

                            dt = dt.astimezone(UTC)

                        except ValueError:
                            skipped += 1
                            continue

                        # 取得区間の境界で重複しないようにする。
                        if not (chunk_start <= dt < chunk_end):
                            continue

                        minute = dt.replace(second=0, microsecond=0)
                        observation = (instance_id, minute)

                        if in_month:
                            month_observed.add(observation)

                        if in_timeline:
                            timeline_observed.add(observation)

            except Exception as error:
                failed = True

                print(
                    f"メモリ取得失敗: {service_id} "
                    f"{iso_utc(chunk_start)} ～ {iso_utc(chunk_end)} "
                    f"({type(error).__name__}: {error})",
                    file=sys.stderr,
                    flush=True,
                )

            if in_month:
                month_failed += int(failed)
                month_skipped += skipped

            if in_timeline:
                timeline_failed += int(failed)
                timeline_skipped += skipped

            chunk_start = chunk_end

    def status_for(observed, failed, skipped):
        if failed or skipped:
            return "partial"

        if observed:
            return "ok"

        return "empty"

    timeline_instances = {}

    for instance_id, minute in timeline_observed:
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
        "status": status_for(
            month_observed,
            month_failed,
            month_skipped,
        ),
        "minutes": len(month_observed),
        "instance_count": len({
            instance_id
            for instance_id, _ in month_observed
        }),
        "failed_chunks": month_failed,
        "skipped_items": month_skipped,
        "timeline_status": status_for(
            timeline_observed,
            timeline_failed,
            timeline_skipped,
        ),
        "timeline_failed_chunks": timeline_failed,
        "timeline_skipped_items": timeline_skipped,
        "timeline_observations": timeline_observations,
    }


def main():
    api_key = os.environ.get("RENDER_API_KEY")
    account_id = os.environ.get("ACCOUNT_ID")
    output_file = os.environ.get("OUTPUT_FILE")

    if not api_key:
        raise RuntimeError("RENDER_API_KEY が設定されていません")

    if not account_id:
        raise RuntimeError("ACCOUNT_ID が設定されていません")

    if not output_file:
        raise RuntimeError("OUTPUT_FILE が設定されていません")

    data_file = Path(output_file)

    # 取得区間の境界を分単位にそろえる。
    end = datetime.now(UTC).replace(second=0, microsecond=0)

    month_start = end.astimezone(JST).replace(
        day=1,
        hour=0,
        minute=0,
        second=0,
        microsecond=0,
    ).astimezone(UTC)

    timeline_start = end - timedelta(hours=24)

    print(f"アカウント: {account_id}")
    print(f"今月の開始: {iso_utc(month_start)}")
    print(f"タイムライン開始: {iso_utc(timeline_start)}")
    print(f"取得終了: {iso_utc(end)}")

    # 一覧取得に失敗した場合は既存ファイルを残す。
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

        try:
            result["bandwidth"] = fetch_metric(
                "bandwidth",
                service["id"],
                month_start,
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
                flush=True,
            )

        if service["type"] == "web_service":
            try:
                result["instance_hours_estimate"] = (
                    estimate_instance_minutes(
                        service["id"],
                        month_start,
                        end,
                        api_key,
                    )
                )

            except Exception as error:
                print(
                    f"稼働時間推定失敗: {service['name']} "
                    f"({type(error).__name__}: {error})",
                    file=sys.stderr,
                    flush=True,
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
        "account_id": account_id,
        "generated_at": iso_utc(end),
        "period_start": iso_utc(month_start),
        "period_end": iso_utc(end),
        "period_timezone": "Asia/Tokyo",
        "timeline_start": iso_utc(timeline_start),
        "timeline_end": iso_utc(end),
        "bandwidth_resolution_seconds": 3600,
        "memory_resolution_seconds": 60,
        "services": results,
    }

    temporary_file = data_file.with_name(data_file.name + ".tmp")

    temporary_file.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    temporary_file.replace(data_file)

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

    print(f"保存先: {data_file}")
    print(f"サービス数: {len(results)}")
    print(f"通信量取得エラー: {bandwidth_errors}")
    print(f"稼働時間の一部失敗・エラー: {estimate_issues}")
    print(f"タイムラインの一部失敗・エラー: {timeline_issues}")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(
            f"収集失敗: {type(error).__name__}: {error}",
            file=sys.stderr,
        )
        sys.exit(1)
