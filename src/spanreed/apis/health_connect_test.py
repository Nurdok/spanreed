import asyncio
import datetime
import json
from unittest.mock import patch

import pytest

from spanreed.apis.health_connect import (
    INBOX_MAX_LENGTH,
    HealthConnectApi,
    HealthConnectStore,
    HeartRateSample,
    StepsRecord,
    daily_heart_rate_metrics,
    daily_vo2_max,
    heart_rate_zone_minutes,
    max_heart_rate,
    daily_step_total,
    local_date,
    parse_deletions,
    parse_instant,
    parse_payload,
    percentile,
)
from spanreed.test_utils import FakeRedis, mock_user_find_by_id

UTC = datetime.timezone.utc


# --- parse_instant / parse_payload -------------------------------------------


def test_parse_instant_accepts_java_instant_formats() -> None:
    assert parse_instant("2026-05-09T12:34:56Z") == datetime.datetime(
        2026, 5, 9, 12, 34, 56, tzinfo=UTC
    )
    assert parse_instant("2026-05-09T12:34:56.789Z") == datetime.datetime(
        2026, 5, 9, 12, 34, 56, 789000, tzinfo=UTC
    )
    # Nanosecond precision is truncated to microseconds.
    assert parse_instant("2026-05-09T12:34:56.123456789Z") == datetime.datetime(
        2026, 5, 9, 12, 34, 56, 123456, tzinfo=UTC
    )


def test_parse_instant_assumes_utc_for_naive_strings() -> None:
    assert parse_instant("2026-05-09T12:34:56").tzinfo == UTC


def test_parse_instant_rejects_non_strings() -> None:
    with pytest.raises(ValueError):
        parse_instant(1700000000)


def test_parse_payload_full_example() -> None:
    data = {
        "timestamp": "2026-05-09T14:00:00.123Z",
        "app_version": "1.2.3",
        "steps": [
            {
                "count": 8421,
                "start_time": "2026-05-08T00:00:00Z",
                "end_time": "2026-05-09T00:00:00Z",
            }
        ],
        "heart_rate": [
            {"bpm": 72, "time": "2026-05-09T08:15:00Z"},
            {"bpm": 65, "time": "2026-05-09T08:16:00Z"},
        ],
        "resting_heart_rate": [{"bpm": 58, "time": "2026-05-09T06:00:00Z"}],
    }

    payload = parse_payload(data)

    assert payload.app_version == "1.2.3"
    assert payload.steps == [
        StepsRecord(
            start_time=datetime.datetime(2026, 5, 8, tzinfo=UTC),
            end_time=datetime.datetime(2026, 5, 9, tzinfo=UTC),
            count=8421,
        )
    ]
    assert payload.heart_rate == [
        HeartRateSample(datetime.datetime(2026, 5, 9, 8, 15, tzinfo=UTC), 72),
        HeartRateSample(datetime.datetime(2026, 5, 9, 8, 16, tzinfo=UTC), 65),
    ]
    assert payload.resting_heart_rate == [
        HeartRateSample(datetime.datetime(2026, 5, 9, 6, 0, tzinfo=UTC), 58)
    ]
    assert payload.unknown_types == []
    assert payload.skipped_records == 0
    assert not payload.is_empty()


def test_parse_payload_metadata_only_is_empty() -> None:
    payload = parse_payload({"timestamp": "2026-05-09T14:00:00Z", "app_version": "1"})
    assert payload.is_empty()
    assert payload.unknown_types == []


def test_parse_payload_skips_malformed_records_but_keeps_the_rest() -> None:
    data = {
        "heart_rate": [
            {"bpm": 72, "time": "2026-05-09T08:15:00Z"},
            {"bpm": "not-a-number", "time": "2026-05-09T08:16:00Z"},
            {"time": "2026-05-09T08:17:00Z"},  # missing bpm
            "garbage",
            {"bpm": 70, "time": "2026-05-09T08:18:00Z"},
        ],
        "steps": [
            {"count": 10, "start_time": "2026-05-09T08:00:00Z"},  # missing end
            {
                "count": 20,
                "start_time": "2026-05-09T09:00:00Z",
                "end_time": "2026-05-09T09:10:00Z",
            },
        ],
    }

    payload = parse_payload(data)

    assert [s.bpm for s in payload.heart_rate] == [72, 70]
    assert [r.count for r in payload.steps] == [20]
    assert payload.skipped_records == 4


def test_parse_payload_ignores_non_list_types() -> None:
    payload = parse_payload({"heart_rate": {"bpm": 72}, "steps": "nope"})
    assert payload.is_empty()
    assert payload.skipped_records == 0


def test_parse_payload_collects_unknown_types() -> None:
    payload = parse_payload(
        {
            "timestamp": "2026-05-09T14:00:00Z",
            "sleep": [{"start_time": "x", "end_time": "y"}],
            "weight": [{"kg": 70.0, "time": "z"}],
        }
    )
    assert payload.unknown_types == ["sleep", "weight"]
    assert payload.is_empty()


def test_parse_payload_rejects_non_object() -> None:
    with pytest.raises(ValueError):
        parse_payload([1, 2, 3])


# --- local_date --------------------------------------------------------------


def test_local_date_buckets_by_timezone() -> None:
    # 23:30 UTC on the 8th is already the 9th in UTC+3.
    instant = datetime.datetime(2026, 5, 8, 23, 30, tzinfo=UTC)
    plus3 = datetime.timezone(datetime.timedelta(hours=3))
    assert local_date(instant, plus3) == datetime.date(2026, 5, 9)
    assert local_date(instant, UTC) == datetime.date(2026, 5, 8)


# --- daily_step_total --------------------------------------------------------


def test_daily_step_total_sums_counts() -> None:
    t = datetime.datetime(2026, 5, 9, 8, 0, tzinfo=UTC)
    records = [
        StepsRecord(t, t + datetime.timedelta(minutes=10), 120),
        StepsRecord(
            t + datetime.timedelta(hours=1),
            t + datetime.timedelta(hours=1, minutes=5),
            30,
        ),
    ]
    assert daily_step_total(records) == 150
    assert daily_step_total([]) == 0


PLUS2 = datetime.timezone(datetime.timedelta(hours=2))


def test_daily_step_total_prefers_a_day_total_over_buckets() -> None:
    # Minute buckets stored before the app was switched to daily resolution,
    # then the day total from midnight to now.
    midnight = datetime.datetime(2026, 12, 23, 0, 0, tzinfo=PLUS2)
    minute = datetime.timedelta(minutes=1)
    buckets = [
        StepsRecord(midnight + i * minute, midnight + (i + 1) * minute, 3)
        for i in range(900)
    ]
    day_total = StepsRecord(
        midnight, midnight + datetime.timedelta(hours=16, minutes=30), 4751
    )
    assert daily_step_total([*buckets, day_total]) == 4751


def test_daily_step_total_takes_the_longest_day_total() -> None:
    # A changed record can make the app send the oldest day of its read
    # window again, from the window start rather than midnight.
    midnight = datetime.datetime(2026, 12, 21, 0, 0, tzinfo=PLUS2)
    next_midnight = midnight + datetime.timedelta(days=1)
    full_day = StepsRecord(midnight, next_midnight, 9000)
    partial = StepsRecord(midnight + datetime.timedelta(hours=16), next_midnight, 2500)
    assert daily_step_total([partial, full_day]) == 9000
    # The same span: the one that ends later wins.
    earlier = StepsRecord(midnight, midnight + datetime.timedelta(hours=10), 6000)
    later = StepsRecord(
        midnight + datetime.timedelta(hours=1),
        midnight + datetime.timedelta(hours=11),
        6500,
    )
    assert daily_step_total([earlier, later]) == 6500


def test_daily_step_total_sums_hour_buckets() -> None:
    # Buckets of exactly an hour are not day totals.
    t = datetime.datetime(2026, 5, 9, 8, 0, tzinfo=UTC)
    hour = datetime.timedelta(hours=1)
    records = [StepsRecord(t, t + hour, 500), StepsRecord(t + hour, t + 2 * hour, 700)]
    assert daily_step_total(records) == 1200


# --- HealthConnectStore ------------------------------------------------------


PLUS3 = datetime.timezone(datetime.timedelta(hours=3))


def test_store_heart_rate_roundtrip_and_date_bucketing() -> None:
    fake = FakeRedis()
    user = mock_user_find_by_id(4)
    samples = [
        # 23:30 UTC on the 8th → the 9th in UTC+3.
        HeartRateSample(datetime.datetime(2026, 5, 8, 23, 30, tzinfo=UTC), 60),
        HeartRateSample(datetime.datetime(2026, 5, 9, 8, 15, tzinfo=UTC), 72),
        HeartRateSample(datetime.datetime(2026, 5, 8, 10, 0, tzinfo=UTC), 80),
    ]

    with patch("spanreed.apis.health_connect.redis_api", new=fake):
        store = HealthConnectStore(user, tz=PLUS3)
        touched = asyncio.run(store.add_heart_rate(samples))
        day8 = asyncio.run(store.get_heart_rate(datetime.date(2026, 5, 8)))
        day9 = asyncio.run(store.get_heart_rate(datetime.date(2026, 5, 9)))
        day10 = asyncio.run(store.get_heart_rate(datetime.date(2026, 5, 10)))

    assert touched == {datetime.date(2026, 5, 8), datetime.date(2026, 5, 9)}
    assert day8 == [samples[2]]
    # Sorted by time on read.
    assert day9 == [samples[0], samples[1]]
    assert day10 == []
    # Every touched day hash gets a TTL.
    assert fake.expirations == {
        "health-connect:4:heart-rate:2026-05-08": 30 * 24 * 3600,
        "health-connect:4:heart-rate:2026-05-09": 30 * 24 * 3600,
    }


def test_store_redelivered_sample_overwrites_in_place() -> None:
    fake = FakeRedis()
    user = mock_user_find_by_id(4)
    t = datetime.datetime(2026, 5, 9, 8, 15, tzinfo=UTC)

    with patch("spanreed.apis.health_connect.redis_api", new=fake):
        store = HealthConnectStore(user, tz=UTC)
        asyncio.run(store.add_heart_rate([HeartRateSample(t, 72)]))
        # Same instant re-sent (watermark overlap), with a corrected value.
        asyncio.run(store.add_heart_rate([HeartRateSample(t, 70)]))
        day = asyncio.run(store.get_heart_rate(datetime.date(2026, 5, 9)))

    assert day == [HeartRateSample(t, 70)]


def test_store_heart_rate_dates_cover_both_record_types_of_one_user() -> None:
    fake = FakeRedis()
    store = HealthConnectStore(mock_user_find_by_id(4), tz=UTC)
    other = HealthConnectStore(mock_user_find_by_id(40), tz=UTC)

    def at(day: int) -> datetime.datetime:
        return datetime.datetime(2026, 5, day, 8, 0, tzinfo=UTC)

    with patch("spanreed.apis.health_connect.redis_api", new=fake):
        assert asyncio.run(store.get_heart_rate_dates()) == []
        asyncio.run(store.add_heart_rate([HeartRateSample(at(9), 72)]))
        asyncio.run(store.add_heart_rate([HeartRateSample(at(2), 70)]))
        asyncio.run(store.add_resting_heart_rate([HeartRateSample(at(9), 58)]))
        asyncio.run(store.add_resting_heart_rate([HeartRateSample(at(5), 57)]))
        asyncio.run(other.add_heart_rate([HeartRateSample(at(20), 80)]))
        dates = asyncio.run(store.get_heart_rate_dates())

    assert dates == [
        datetime.date(2026, 5, 2),
        datetime.date(2026, 5, 5),
        datetime.date(2026, 5, 9),
    ]


def test_store_resting_heart_rate_is_kept_separately() -> None:
    fake = FakeRedis()
    user = mock_user_find_by_id(4)
    t = datetime.datetime(2026, 5, 9, 8, 15, tzinfo=UTC)

    with patch("spanreed.apis.health_connect.redis_api", new=fake):
        store = HealthConnectStore(user, tz=UTC)
        asyncio.run(store.add_heart_rate([HeartRateSample(t, 72)]))
        asyncio.run(store.add_resting_heart_rate([HeartRateSample(t, 58)]))
        hr = asyncio.run(store.get_heart_rate(datetime.date(2026, 5, 9)))
        rhr = asyncio.run(store.get_resting_heart_rate(datetime.date(2026, 5, 9)))

    assert [s.bpm for s in hr] == [72]
    assert [s.bpm for s in rhr] == [58]


def test_store_steps_roundtrip_bucketed_by_start() -> None:
    fake = FakeRedis()
    user = mock_user_find_by_id(4)
    records = [
        StepsRecord(
            start_time=datetime.datetime(2026, 5, 9, 8, 0, tzinfo=UTC),
            end_time=datetime.datetime(2026, 5, 9, 8, 10, tzinfo=UTC),
            count=120,
        ),
        # Straddles midnight UTC; bucketed on its start date.
        StepsRecord(
            start_time=datetime.datetime(2026, 5, 9, 23, 55, tzinfo=UTC),
            end_time=datetime.datetime(2026, 5, 10, 0, 5, tzinfo=UTC),
            count=30,
        ),
    ]

    with patch("spanreed.apis.health_connect.redis_api", new=fake):
        store = HealthConnectStore(user, tz=UTC)
        touched = asyncio.run(store.add_steps(records))
        day9 = asyncio.run(store.get_steps(datetime.date(2026, 5, 9)))
        day10 = asyncio.run(store.get_steps(datetime.date(2026, 5, 10)))

    assert touched == {datetime.date(2026, 5, 9)}
    assert day9 == records
    assert day10 == []


def test_store_keeps_records_as_sent_and_replaces_a_resent_one() -> None:
    fake = FakeRedis()
    store = HealthConnectStore(mock_user_find_by_id(4), tz=UTC)
    day = datetime.date(2026, 5, 9)
    first = {"bpm": 72, "time": "2026-05-09T08:15:00Z", "source": "watch"}
    corrected = {"bpm": 70, "time": "2026-05-09T08:15:00Z", "source": "watch"}

    with patch("spanreed.apis.health_connect.redis_api", new=fake):
        asyncio.run(store.add_records("heart_rate", [first]))
        asyncio.run(store.add_records("heart_rate", [corrected]))
        raw = asyncio.run(store.get_raw_records("heart-rate", day))
        samples = asyncio.run(store.get_heart_rate(day))

    assert raw == [corrected]
    assert [s.bpm for s in samples] == [70]


def test_store_keeps_malformed_records_out_of_the_metrics() -> None:
    fake = FakeRedis()
    store = HealthConnectStore(mock_user_find_by_id(4), tz=UTC)
    day = datetime.date(2026, 5, 9)
    good = {"bpm": 72, "time": "2026-05-09T08:15:00Z"}
    no_bpm = {"time": "2026-05-09T09:00:00Z"}
    received = datetime.datetime(2026, 5, 9, 14, 0, tzinfo=UTC)

    with patch("spanreed.apis.health_connect.redis_api", new=fake):
        asyncio.run(store.add_records("heart_rate", [good, no_bpm, 5], received))
        raw = asyncio.run(store.get_raw_records("heart-rate", day))
        samples = asyncio.run(store.get_heart_rate(day))

    # Timed records first, then the one that has no timestamp.
    assert raw == [good, no_bpm, 5]
    assert [s.bpm for s in samples] == [72]


def test_store_does_not_duplicate_an_unknown_record_sent_twice() -> None:
    fake = FakeRedis()
    store = HealthConnectStore(mock_user_find_by_id(4), tz=UTC)
    day = datetime.date(2026, 5, 9)
    record = {"kilograms": 70.5, "time": "2026-05-09T07:00:00Z"}
    changed = {"kilograms": 70.1, "time": "2026-05-09T07:00:00Z"}

    with patch("spanreed.apis.health_connect.redis_api", new=fake):
        asyncio.run(store.add_records("weight", [record]))
        asyncio.run(store.add_records("weight", [dict(reversed(record.items()))]))
        once = asyncio.run(store.get_raw_records("weight", day))
        asyncio.run(store.add_records("weight", [changed]))
        both = asyncio.run(store.get_raw_records("weight", day))

    assert once == [record]
    assert sorted(r["kilograms"] for r in both) == [70.1, 70.5]


def test_store_add_payload_skips_metadata_and_bad_type_names() -> None:
    fake = FakeRedis()
    store = HealthConnectStore(mock_user_find_by_id(4), tz=UTC)
    day = datetime.date(2026, 5, 9)

    with patch("spanreed.apis.health_connect.redis_api", new=fake):
        touched = asyncio.run(
            store.add_payload(
                {
                    "timestamp": "2026-05-09T14:00:00Z",
                    "app_version": "1.2.3",
                    "bad:name": [{"x": 1}],
                    # Not a list: kept as one record.
                    "device": {"model": "Pixel"},
                    "steps": [],
                }
            )
        )
        days = asyncio.run(store.get_stored_days())
        device = asyncio.run(store.get_raw_records("device", day))

    assert touched == {"device": {day}}
    assert days == [("device", day)]
    assert device == [{"model": "Pixel"}]


def test_store_delete_dates_removes_every_record_type() -> None:
    fake = FakeRedis()
    store = HealthConnectStore(mock_user_find_by_id(4), tz=UTC)
    day = datetime.date(2026, 5, 9)
    other_day = datetime.date(2026, 5, 10)

    with patch("spanreed.apis.health_connect.redis_api", new=fake):
        asyncio.run(
            store.add_payload(
                {
                    "heart_rate": [{"bpm": 72, "time": "2026-05-09T08:15:00Z"}],
                    "sleep": [{"session_end_time": "2026-05-09T06:00:00Z"}],
                    "weight": [{"kilograms": 70.5, "time": "2026-05-10T07:00:00Z"}],
                }
            )
        )
        deleted = asyncio.run(store.delete_dates([day]))
        days = asyncio.run(store.get_stored_days())

    assert deleted == 2
    assert days == [("weight", other_day)]


def test_store_decodes_bytes_from_real_redis() -> None:
    """The real client returns bytes for hash fields and values."""
    fake = FakeRedis()
    user = mock_user_find_by_id(4)
    t = datetime.datetime(2026, 5, 9, 8, 15, tzinfo=UTC)
    epoch_ms = int(t.timestamp() * 1000)
    fake.hashes["health-connect:4:heart-rate:2026-05-09"] = {
        str(epoch_ms).encode(): b"72"
    }
    fake.hashes["health-connect:4:steps:2026-05-09"] = {
        str(epoch_ms).encode(): f"{epoch_ms + 60_000}:15".encode()
    }

    with patch("spanreed.apis.health_connect.redis_api", new=fake):
        store = HealthConnectStore(user, tz=UTC)
        hr = asyncio.run(store.get_heart_rate(datetime.date(2026, 5, 9)))
        steps = asyncio.run(store.get_steps(datetime.date(2026, 5, 9)))

    assert hr == [HeartRateSample(t, 72)]
    assert steps == [
        StepsRecord(start_time=t, end_time=t + datetime.timedelta(minutes=1), count=15)
    ]


# --- HealthConnectApi (token registry + inbox) -------------------------------


def test_token_registry_roundtrip() -> None:
    fake = FakeRedis()
    user = mock_user_find_by_id(4)
    token = HealthConnectApi.generate_token()

    with patch("spanreed.apis.health_connect.redis_api", new=fake):
        assert asyncio.run(HealthConnectApi.user_id_for_token(token)) is None
        asyncio.run(HealthConnectApi.register_token(user, token))
        assert asyncio.run(HealthConnectApi.user_id_for_token(token)) == 4
        assert asyncio.run(HealthConnectApi.user_id_for_token("")) is None
        asyncio.run(HealthConnectApi.unregister_token(token))
        assert asyncio.run(HealthConnectApi.user_id_for_token(token)) is None

    # The raw token never appears in a key name.
    assert all(token not in key for key in fake.strings)


def test_generate_token_is_unique_and_long() -> None:
    a = HealthConnectApi.generate_token()
    b = HealthConnectApi.generate_token()
    assert a != b
    assert len(a) >= 40


def test_handle_webhook_rejects_unknown_token_without_queueing() -> None:
    fake = FakeRedis()
    with patch("spanreed.apis.health_connect.redis_api", new=fake):
        status = asyncio.run(HealthConnectApi.handle_webhook("nope", "{}"))
    assert status == 401
    assert fake.lists == {}


def test_handle_webhook_rejects_bad_json() -> None:
    fake = FakeRedis()
    user = mock_user_find_by_id(4)
    token = "t0k3n"
    with patch("spanreed.apis.health_connect.redis_api", new=fake):
        asyncio.run(HealthConnectApi.register_token(user, token))
        assert asyncio.run(HealthConnectApi.handle_webhook(token, "{not json")) == 400
        assert asyncio.run(HealthConnectApi.handle_webhook(token, "[1, 2]")) == 400
    assert fake.lists == {}


def test_handle_webhook_queues_raw_body_for_user() -> None:
    fake = FakeRedis()
    user = mock_user_find_by_id(4)
    token = "t0k3n"
    body = json.dumps({"heart_rate": [{"bpm": 72, "time": "2026-05-09T08:15:00Z"}]})

    with patch("spanreed.apis.health_connect.redis_api", new=fake):
        asyncio.run(HealthConnectApi.register_token(user, token))
        status = asyncio.run(HealthConnectApi.handle_webhook(token, body))
        # The plugin drains oldest-first.
        dequeued = asyncio.run(HealthConnectApi.dequeue_payload(user))
        empty = asyncio.run(HealthConnectApi.dequeue_payload(user))

    assert status == 202
    assert dequeued == body
    assert empty is None


def test_dequeue_preserves_delivery_order() -> None:
    fake = FakeRedis()
    user = mock_user_find_by_id(4)
    with patch("spanreed.apis.health_connect.redis_api", new=fake):
        asyncio.run(HealthConnectApi.enqueue_payload(4, "first"))
        asyncio.run(HealthConnectApi.enqueue_payload(4, "second"))
        assert asyncio.run(HealthConnectApi.dequeue_payload(user)) == "first"
        assert asyncio.run(HealthConnectApi.dequeue_payload(user)) == "second"


def test_dequeue_decodes_bytes() -> None:
    fake = FakeRedis()
    user = mock_user_find_by_id(4)
    fake.lists[HealthConnectApi.inbox_key(4)] = [b"{}"]
    with patch("spanreed.apis.health_connect.redis_api", new=fake):
        assert asyncio.run(HealthConnectApi.dequeue_payload(user)) == "{}"


def test_inbox_is_capped() -> None:
    fake = FakeRedis()
    with patch("spanreed.apis.health_connect.redis_api", new=fake):
        for i in range(INBOX_MAX_LENGTH + 10):
            asyncio.run(HealthConnectApi.enqueue_payload(4, str(i)))
    inbox = fake.lists[HealthConnectApi.inbox_key(4)]
    assert len(inbox) == INBOX_MAX_LENGTH
    # Newest kept at the head, oldest dropped from the tail.
    assert inbox[0] == str(INBOX_MAX_LENGTH + 9)
    assert inbox[-1] == "10"


@pytest.mark.parametrize(
    "header, expected",
    [
        ("Bearer abc", "abc"),
        ("bearer abc", "abc"),
        ("BEARER  abc ", "abc"),
        ("Bearer `abc`", "abc"),
        ("  Bearer abc\n", "abc"),
        ("abc", ""),
        ("Basic abc", ""),
        ("", ""),
    ],
)
def test_token_from_header(header: str, expected: str) -> None:
    assert HealthConnectApi.token_from_header(header) == expected


# --- daily heart rate metrics --------------------------------------------------


def test_percentile_interpolates_like_numpy() -> None:
    assert percentile([1, 2, 3, 4], 50) == 2.5
    assert percentile([10], 95) == 10
    assert percentile([5, 1, 3], 0) == 1
    assert percentile([5, 1, 3], 100) == 5
    with pytest.raises(ValueError):
        percentile([], 50)


def test_daily_heart_rate_metrics() -> None:
    t = datetime.datetime(2026, 5, 9, 8, 0, tzinfo=datetime.timezone.utc)
    hr = [HeartRateSample(t, b) for b in range(60, 161)]
    resting = [
        HeartRateSample(t + datetime.timedelta(hours=2), 54),
        HeartRateSample(t, 58),
    ]
    assert daily_heart_rate_metrics(hr, resting) == {
        "heart-rate-p5": 65,
        "heart-rate-avg": 110,
        "heart-rate-p95": 155,
        "heart-rate-p98": 158,
        "heart-rate-p99": 159,
        "resting-heart-rate": 54,
    }


def test_daily_vo2_max_takes_the_last_well_formed_measurement() -> None:
    records = [
        {"ml_per_kg_per_min": 45.26, "time": "2026-05-09T18:00:00Z"},
        {"ml_per_kg_per_min": 44.8, "time": "2026-05-09T07:00:00Z"},
        # Skipped: no value, a value that is not a number, no time, not a dict.
        {"time": "2026-05-09T20:00:00Z"},
        {"ml_per_kg_per_min": "high", "time": "2026-05-09T21:00:00Z"},
        {"ml_per_kg_per_min": True, "time": "2026-05-09T22:00:00Z"},
        {"ml_per_kg_per_min": 99},
        7,
    ]

    assert daily_vo2_max(records) == 45.3
    assert (
        daily_vo2_max([{"ml_per_kg_per_min": 45, "time": "2026-05-09T07:00:00Z"}])
        == 45.0
    )
    assert daily_vo2_max([]) is None
    assert daily_vo2_max([{"bpm": 60, "time": "2026-05-09T07:00:00Z"}]) is None


def test_parse_payload_does_not_list_vo2_max_as_unknown() -> None:
    payload = parse_payload(
        {
            "vo2_max": [{"ml_per_kg_per_min": 45.3, "time": "2026-05-09T07:00:00Z"}],
            "sleep": [],
        }
    )

    assert payload.unknown_types == ["sleep"]


def test_max_heart_rate_uses_the_tanaka_formula() -> None:
    assert max_heart_rate(40) == pytest.approx(180)
    assert max_heart_rate(0) == pytest.approx(208)


def test_heart_rate_zone_minutes_counts_each_clock_minute_once() -> None:
    start = datetime.datetime(2026, 5, 9, 8, 0, tzinfo=UTC)

    def at(minute: int, second: int, bpm: int) -> HeartRateSample:
        return HeartRateSample(
            start + datetime.timedelta(minutes=minute, seconds=second), bpm
        )

    samples = [
        at(0, 0, 100),  # below 64% of 180 (115.2)
        at(1, 0, 115),  # just below moderate
        at(2, 0, 116),  # moderate
        at(3, 0, 138),  # moderate: just below 77% (138.6)
        at(4, 0, 139),  # vigorous
        # Sixty samples in one minute are one vigorous minute, not sixty.
        *[at(5, second, 160) for second in range(60)],
        # The average of a minute decides: (100 + 150) / 2 = 125 is moderate.
        at(6, 0, 100),
        at(6, 30, 150),
    ]

    assert heart_rate_zone_minutes(samples, max_hr=180) == {
        "hr-moderate-minutes": 3,
        "hr-vigorous-minutes": 2,
    }
    assert heart_rate_zone_minutes([], max_hr=180) == {
        "hr-moderate-minutes": 0,
        "hr-vigorous-minutes": 0,
    }


def test_daily_heart_rate_metrics_adds_zone_minutes_for_a_max_hr() -> None:
    t = datetime.datetime(2026, 5, 9, 8, 0, tzinfo=UTC)
    hr = [HeartRateSample(t + datetime.timedelta(minutes=i), 150) for i in range(4)]

    metrics = daily_heart_rate_metrics(hr, [], max_hr=180)

    assert metrics["hr-moderate-minutes"] == 0
    assert metrics["hr-vigorous-minutes"] == 4
    assert "hr-vigorous-minutes" not in daily_heart_rate_metrics(hr, [])
    # No heart rate samples: no zone minutes, even with a resting record.
    assert daily_heart_rate_metrics([], [HeartRateSample(t, 50)], max_hr=180) == {
        "resting-heart-rate": 50
    }


def test_daily_heart_rate_metrics_leaves_out_missing_data() -> None:
    t = datetime.datetime(2026, 5, 9, 8, 0, tzinfo=datetime.timezone.utc)
    assert daily_heart_rate_metrics([], []) == {}
    assert daily_heart_rate_metrics([], [HeartRateSample(t, 50)]) == {
        "resting-heart-rate": 50
    }


# --- timezone and deleted ------------------------------------------------------


def _steps(record_id: str, hour: int, count: int = 100) -> dict:
    """Return a steps record of 2026-05-09 as the bridge app sends it."""
    return {
        "count": count,
        "start_time": f"2026-05-09T{hour:02d}:00:00Z",
        "end_time": f"2026-05-09T{hour:02d}:10:00Z",
        "metadata": {"id": record_id, "data_origin": "com.example"},
    }


def test_parse_payload_does_not_list_timezone_or_deleted_as_record_types() -> None:
    payload = parse_payload(
        {
            "timestamp": "2026-05-09T14:00:00Z",
            "timezone": "Asia/Kolkata",
            "deleted": [{"type": "steps", "id": "a"}],
            "sleep": [{}],
        }
    )

    assert payload.unknown_types == ["sleep"]
    assert payload.is_empty()


def test_parse_deletions_groups_ids_by_type_and_skips_bad_entries() -> None:
    assert parse_deletions(
        {
            "deleted": [
                {"type": "steps", "id": "a"},
                {"type": "steps", "id": "b"},
                {"type": "heart_rate", "id": "c"},
                {"type": "steps"},
                {"type": "steps", "id": ""},
                {"type": 5, "id": "d"},
                {"type": "steps", "id": 7},
                "steps",
            ]
        }
    ) == {"steps": {"a", "b"}, "heart_rate": {"c"}}
    assert parse_deletions({}) == {}
    assert parse_deletions({"deleted": {"type": "steps", "id": "a"}}) == {}


def test_store_add_payload_does_not_store_timezone() -> None:
    fake = FakeRedis()
    store = HealthConnectStore(mock_user_find_by_id(4), tz=UTC)

    with patch("spanreed.apis.health_connect.redis_api", new=fake):
        touched = asyncio.run(
            store.add_payload(
                {
                    "timestamp": "2026-05-09T14:00:00Z",
                    "app_version": "1.2.3",
                    "timezone": "UTC",
                }
            )
        )

    assert touched == {}
    assert fake.hashes == {}


def test_store_add_payload_keeps_deleted_as_raw_data() -> None:
    fake = FakeRedis()
    store = HealthConnectStore(mock_user_find_by_id(4), tz=UTC)
    day = datetime.date(2026, 5, 9)
    entries = [{"type": "steps", "id": "a"}, {"type": "sleep", "id": "b"}]

    with patch("spanreed.apis.health_connect.redis_api", new=fake):
        touched = asyncio.run(
            store.add_payload({"timestamp": "2026-05-09T14:00:00Z", "deleted": entries})
        )
        stored = asyncio.run(store.get_raw_records("deleted", day))

    assert touched == {"deleted": {day}}
    assert sorted(stored, key=lambda entry: entry["id"]) == entries


def test_store_apply_deletions_removes_matching_records_and_keeps_a_copy() -> None:
    fake = FakeRedis()
    store = HealthConnectStore(mock_user_find_by_id(4), tz=UTC)
    day = datetime.date(2026, 5, 9)
    received_day = datetime.date(2026, 5, 11)
    kept, gone = _steps("keep", 8, 100), _steps("gone", 9, 250)
    # Same id as the deleted steps record, but another type: not touched.
    weight = {
        "kilograms": 70.5,
        "time": "2026-05-09T07:00:00Z",
        "metadata": {"id": "gone"},
    }

    with patch("spanreed.apis.health_connect.redis_api", new=fake):
        asyncio.run(store.add_payload({"steps": [kept, gone], "weight": [weight]}))
        result = asyncio.run(
            store.apply_deletions(
                {
                    "timestamp": "2026-05-11T10:00:00Z",
                    "deleted": [
                        {"type": "steps", "id": "gone"},
                        {"type": "steps", "id": "never-sent"},
                    ],
                }
            )
        )
        steps = asyncio.run(store.get_steps(day))
        raw_weight = asyncio.run(store.get_raw_records("weight", day))
        copies = asyncio.run(store.get_raw_records("deleted-records", received_day))

    assert [record.count for record in steps] == [100]
    assert raw_weight == [weight]
    assert copies == [{"type": "steps", "record": gone}]
    assert result.removed_records == 1
    assert result.unmatched_ids == 1
    assert result.touched == {"steps": {day}, "deleted-records": {received_day}}
    assert result.emptied == set()


def test_store_apply_deletions_removes_every_record_with_the_id() -> None:
    """An edited record of a type with no known shape is stored twice."""
    fake = FakeRedis()
    store = HealthConnectStore(mock_user_find_by_id(4), tz=UTC)
    day = datetime.date(2026, 5, 9)
    other_day = datetime.date(2026, 5, 10)
    first = {"kilograms": 70.5, "time": "2026-05-09T07:00:00Z", "metadata": {"id": "w"}}
    edited = {**first, "kilograms": 70.1}
    later = {"kilograms": 71, "time": "2026-05-10T07:00:00Z", "metadata": {"id": "x"}}

    with patch("spanreed.apis.health_connect.redis_api", new=fake):
        asyncio.run(store.add_payload({"weight": [first, later]}))
        asyncio.run(store.add_payload({"weight": [edited]}))
        result = asyncio.run(
            store.apply_deletions({"deleted": [{"type": "weight", "id": "w"}]})
        )
        days = asyncio.run(store.get_stored_days())

    assert result.removed_records == 2
    assert result.unmatched_ids == 0
    assert result.emptied == {("weight", day)}
    assert ("weight", day) not in days
    assert ("weight", other_day) in days


def test_store_apply_deletions_leaves_records_that_carry_no_id() -> None:
    fake = FakeRedis()
    store = HealthConnectStore(mock_user_find_by_id(4), tz=UTC)
    day = datetime.date(2026, 5, 9)
    records = [
        {"bpm": 72, "time": "2026-05-09T08:15:00Z"},
        # An id at the top level is not the Health Connect id.
        {"bpm": 80, "time": "2026-05-09T08:16:00Z", "id": "a"},
        {"bpm": 90, "time": "2026-05-09T08:17:00Z", "metadata": "a"},
    ]

    with patch("spanreed.apis.health_connect.redis_api", new=fake):
        asyncio.run(store.add_payload({"heart_rate": records}))
        result = asyncio.run(
            store.apply_deletions(
                {
                    "deleted": [
                        {"type": "heart_rate", "id": "a"},
                        {"type": "bad:name", "id": "a"},
                    ]
                }
            )
        )
        stored = asyncio.run(store.get_raw_records("heart-rate", day))

    assert stored == records
    assert result.removed_records == 0
    assert result.unmatched_ids == 2
    assert result.touched == {}


def test_store_apply_deletions_cannot_remove_the_deletion_records() -> None:
    fake = FakeRedis()
    store = HealthConnectStore(mock_user_find_by_id(4), tz=UTC)
    payload = {
        "timestamp": "2026-05-09T14:00:00Z",
        "deleted": [
            {"type": "deleted", "id": "a", "metadata": {"id": "a"}},
            {"type": "deleted_records", "id": "a"},
        ],
    }

    with patch("spanreed.apis.health_connect.redis_api", new=fake):
        asyncio.run(store.add_records("deleted_records", [{"metadata": {"id": "a"}}]))
        asyncio.run(store.add_payload(payload))
        before = {key: dict(value) for key, value in fake.hashes.items()}
        result = asyncio.run(store.apply_deletions(payload))

    assert result.removed_records == 0
    assert fake.hashes == before


def test_handle_webhook_logs_record_types_without_timezone_and_deleted(
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake = FakeRedis()
    user = mock_user_find_by_id(4)
    body = json.dumps(
        {
            "timestamp": "2026-05-09T14:00:00Z",
            "timezone": "UTC",
            "steps": [_steps("a", 8)],
            "deleted": [{"type": "steps", "id": "b"}, {"type": "sleep", "id": "c"}],
        }
    )

    with patch("spanreed.apis.health_connect.redis_api", new=fake):
        asyncio.run(HealthConnectApi.register_token(user, "t0k3n"))
        with caplog.at_level("INFO", logger="spanreed.apis.health_connect"):
            status = asyncio.run(HealthConnectApi.handle_webhook("t0k3n", body))

    assert status == 202
    assert "types=['steps'], deletions=2" in caplog.text
