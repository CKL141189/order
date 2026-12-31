"""Versioned, database-maintained listing metadata; raw order text is untouched."""

METADATA_FUNCTION = r"""
CREATE OR REPLACE FUNCTION order_listing_metadata_v1(raw text)
RETURNS jsonb LANGUAGE plpgsql IMMUTABLE AS $$
DECLARE
    doc jsonb := raw::jsonb;
    booking text[];
    created text[];
    clock text[];
    hour integer;
BEGIN
    booking := regexp_match(COALESCE(doc->>'預約日期', ''),
        '([0-9]{1,2})[[:space:]]*[/／][[:space:]]*([0-9]{1,2})');
    created := regexp_match(COALESCE(doc->>'created_at', ''),
        '^[0-9]{4}/([0-9]{1,2})/([0-9]{1,2})');
    clock := regexp_match(COALESCE(doc->>'預約時間', ''),
        '([0-9]{1,2})[[:space:]]*[:：][[:space:]]*([0-9]{2})');
    hour := clock[1]::int;
    IF strpos(COALESCE(doc->>'預約時間', ''), '下午') > 0 AND hour < 12 THEN
        hour := hour + 12;
    ELSIF strpos(COALESCE(doc->>'預約時間', ''), '上午') > 0 AND hour = 12 THEN
        hour := 0;
    END IF;
    RETURN jsonb_build_object(
        'booking_day', CASE WHEN booking[1]::int BETWEEN 1 AND 12 AND booking[2]::int BETWEEN 1 AND 31
            THEN booking[1]::int * 100 + booking[2]::int END,
        'created_day', CASE WHEN created[1]::int BETWEEN 1 AND 12 AND created[2]::int BETWEEN 1 AND 31
            THEN created[1]::int * 100 + created[2]::int END,
        'created_at', COALESCE(doc->>'created_at', ''),
        'time_minutes', COALESCE(hour * 60 + clock[2]::int, 0),
        'search_text', lower(COALESCE(doc->>'訂單號碼', '') || ' ' || COALESCE(doc->>'聯絡電話', '')),
        'invoice', (COALESCE(doc->>'備註', '') || ' ' || COALESCE(doc->>'付費方式', '')) ~ '(發票|統編|統一編號)',
        'luxury', (COALESCE(doc->>'接送車型', '') || ' ' || COALESCE(doc->>'備註', '')) ~* '(lm|阿法|alphard)',
        'svc', COALESCE(doc->>'服務項目', '') ~ '(單程|包車)');
END $$
"""


CALENDAR_FUNCTION = r"""
CREATE OR REPLACE FUNCTION order_calendar_v1(raw text)
RETURNS jsonb LANGUAGE plpgsql IMMUTABLE AS $$
DECLARE
    doc jsonb := raw::jsonb;
    c text[] := regexp_match(doc->>'created_at', '^([0-9]{4})/([0-9]{1,2})/([0-9]{1,2})');
    b text[] := regexp_match(doc->>'預約日期',
        '(?:([0-9]{4})[[:space:]]*[/／年-][[:space:]]*)?([0-9]{1,2})[[:space:]]*[/／月-][[:space:]]*([0-9]{1,2})');
    created date;
    booked date;
    y integer;
BEGIN
    BEGIN
        created := make_date(c[1]::int, c[2]::int, c[3]::int);
    EXCEPTION WHEN datetime_field_overflow THEN created := NULL;
    END;
    y := coalesce(b[1]::int, extract(year from created)::int);
    IF b[1] IS NULL THEN
        -- Choose the closest calendar year, including December/January rollovers.
        IF b[2]::int - extract(month from created) < -6 THEN y := y + 1;
        ELSIF b[2]::int - extract(month from created) > 6 THEN y := y - 1;
        END IF;
    END IF;
    BEGIN
        booked := make_date(y, b[2]::int, b[3]::int);
    EXCEPTION WHEN datetime_field_overflow THEN booked := NULL;
    END;
    RETURN jsonb_build_object(
        'booking_day', extract(year from booked)::int * 10000 + extract(month from booked)::int * 100 + extract(day from booked)::int,
        'created_day', extract(year from created)::int * 10000 + extract(month from created)::int * 100 + extract(day from created)::int,
        'review', booked IS NULL OR (b[1] IS NULL AND (booked < created OR booked - created > 90)));
END $$
"""


def ensure_listing_schema(cur):
    # Adding a STORED column backfills existing rows atomically. Future inserts,
    # edits and restores are maintained by PostgreSQL, including external writes.
    cur.execute(METADATA_FUNCTION)
    cur.execute("""ALTER TABLE orders ADD COLUMN IF NOT EXISTS listing_meta jsonb
        GENERATED ALWAYS AS (order_listing_metadata_v1(data)) STORED""")
    cur.execute(CALENDAR_FUNCTION)
    cur.execute("""ALTER TABLE orders ADD COLUMN IF NOT EXISTS calendar_meta jsonb
        GENERATED ALWAYS AS (order_calendar_v1(data)) STORED""")
    for column in ("booking_day", "created_day"):
        cur.execute(f"""CREATE INDEX IF NOT EXISTS orders_calendar_{column}_idx
            ON orders (((calendar_meta->>'{column}')::integer))""")
