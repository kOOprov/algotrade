-- Схема БД алготрейдингового проекта. Применяется командой `python -m algotrade initdb`
-- (повторный запуск безопасен: всё через IF NOT EXISTS / ON CONFLICT).

-- ── Справочники ──────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS brokers (
    id      smallserial PRIMARY KEY,
    code    text NOT NULL UNIQUE,          -- tinvest, ...
    name    text NOT NULL
);
INSERT INTO brokers (code, name) VALUES ('tinvest', 'Т-Инвестиции') ON CONFLICT (code) DO NOTHING;

CREATE TABLE IF NOT EXISTS exchanges (
    id      smallserial PRIMARY KEY,
    code    text NOT NULL UNIQUE,          -- MOEX, SPB, OTC, DEALER, UNKNOWN
    name    text NOT NULL
);
INSERT INTO exchanges (code, name) VALUES
    ('MOEX', 'Московская биржа'),
    ('SPB', 'СПБ Биржа'),
    ('OTC', 'Внебиржевой рынок'),
    ('DEALER', 'Дилерская торговля (выходные дни)'),
    ('UNKNOWN', 'Не указана')
ON CONFLICT (code) DO NOTHING;

CREATE TABLE IF NOT EXISTS instruments (
    id                      serial PRIMARY KEY,
    broker_id               smallint NOT NULL REFERENCES brokers (id),
    uid                     text NOT NULL,             -- instrument_uid в T-Invest
    figi                    text,
    ticker                  text NOT NULL,
    class_code              text NOT NULL,
    isin                    text,
    name                    text,
    instrument_type         text,                      -- share, etf, futures, bond, currency...
    currency                text,
    lot                     integer,                   -- бумаг в лоте (объём свечей T-Invest — в лотах)
    min_price_increment     double precision,
    exchange_id             smallint REFERENCES exchanges (id),
    trading_schedule        text,                      -- поле exchange в T-Invest: код расписания торгов
    first_1min_candle_date  timestamptz,
    first_1day_candle_date  timestamptz,
    api_trade_available     boolean,
    for_qual_investor       boolean,
    logo_name               text,
    updated_at              timestamptz NOT NULL DEFAULT now(),
    UNIQUE (broker_id, uid)
);
CREATE INDEX IF NOT EXISTS instruments_ticker_idx ON instruments (ticker, class_code);

-- ── Watch-лист: инструменты, по которым собираются данные и работают стратегии ──
CREATE TABLE IF NOT EXISTS watchlist (
    instrument_id   integer PRIMARY KEY REFERENCES instruments (id) ON DELETE CASCADE,
    enabled         boolean NOT NULL DEFAULT true,
    added_at        timestamptz NOT NULL DEFAULT now(),
    note            text
);

-- ── Свечи ───────────────────────────────────────────────────────────────────
-- Только закрытые свечи. Время ts — начало периода, UTC. volume — в лотах.
CREATE TABLE IF NOT EXISTS candles (
    instrument_id   integer NOT NULL REFERENCES instruments (id),
    tf              text NOT NULL,                     -- 1m, 5m, 15m, 1h, 1d...
    ts              timestamptz NOT NULL,
    open            double precision NOT NULL,
    high            double precision NOT NULL,
    low             double precision NOT NULL,
    close           double precision NOT NULL,
    volume          bigint NOT NULL,
    volume_buy      bigint,
    volume_sell     bigint,
    src             smallint NOT NULL DEFAULT 2,       -- 1 — из потока, 2 — сверена с историей T-Invest
    updated_at      timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (instrument_id, tf, ts)
);

-- Текущая (ещё не закрытая) свеча по каждому инструменту и таймфрейму — для графика.
CREATE TABLE IF NOT EXISTS candles_live (
    instrument_id   integer NOT NULL REFERENCES instruments (id) ON DELETE CASCADE,
    tf              text NOT NULL,
    ts              timestamptz NOT NULL,
    open            double precision NOT NULL,
    high            double precision NOT NULL,
    low             double precision NOT NULL,
    close           double precision NOT NULL,
    volume          bigint NOT NULL,
    last_trade_ts   timestamptz,
    updated_at      timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (instrument_id, tf)
);

-- Какие куски истории уже сверены с T-Invest. Кусок — окно одного запроса
-- GetCandles (сутки для минуток, неделя для часовых, год для дневных).
-- Нет строки — кусок не загружен (пропуск); старый checked_at — пора перепроверить.
CREATE TABLE IF NOT EXISTS sync_chunks (
    instrument_id   integer NOT NULL REFERENCES instruments (id) ON DELETE CASCADE,
    tf              text NOT NULL,
    chunk_start     timestamptz NOT NULL,
    chunk_end       timestamptz NOT NULL,
    candles         integer NOT NULL,                  -- сколько свечей отдал источник
    changed         integer NOT NULL DEFAULT 0,        -- сколько свечей добавилось/исправилось при последней сверке
    checked_at      timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (instrument_id, tf, chunk_start)
);
CREATE INDEX IF NOT EXISTS sync_chunks_checked_idx ON sync_chunks (checked_at);

-- Состояние сервисов (сборщик, робот) — для интерфейса и команды status.
CREATE TABLE IF NOT EXISTS service_status (
    name        text PRIMARY KEY,
    payload     jsonb NOT NULL,
    updated_at  timestamptz NOT NULL DEFAULT now()
);

-- Настройки, изменённые в интерфейсе (окно «Настройки»). Нет строки — действует значение
-- по умолчанию из algotrade/config.py. value — JSON (число или список таймфреймов).
CREATE TABLE IF NOT EXISTS settings (
    key         text PRIMARY KEY,
    value       jsonb NOT NULL,
    updated_at  timestamptz NOT NULL DEFAULT now()
);

-- ── Торговые роботы (по образцу investRobot) ────────────────────────────────
CREATE TABLE IF NOT EXISTS robots (
    id              serial PRIMARY KEY,
    name            text NOT NULL,
    instrument_id   integer NOT NULL REFERENCES instruments (id),
    tf              text NOT NULL,
    strategy        text NOT NULL,                     -- имя файла в strategies/ без расширения
    params          jsonb NOT NULL DEFAULT '{}',       -- параметры стратегии (PARAMS / input.*)
    lots            integer NOT NULL DEFAULT 1,        -- размер позиции в лотах
    allow_short     boolean NOT NULL DEFAULT false,
    mode            text NOT NULL DEFAULT 'signals'    -- signals — только сигналы; sandbox — песочница; real — боевой счёт
                    CHECK (mode IN ('signals', 'sandbox', 'real')),
    account_id      text,                              -- счёт; пусто — TINVEST_ACCOUNT_ID из .env
    enabled         boolean NOT NULL DEFAULT true,
    created_at      timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS robot_signals (
    id              bigserial PRIMARY KEY,
    robot_id        integer NOT NULL REFERENCES robots (id) ON DELETE CASCADE,
    bar_ts          timestamptz NOT NULL,              -- закрытая свеча, на которой посчитан сигнал
    target          smallint NOT NULL,                 -- желаемая позиция: 1 лонг, 0 нет позиции, -1 шорт
    position_lots   integer,                           -- позиция на счёте до сигнала
    order_lots      integer NOT NULL DEFAULT 0,        -- сколько лотов купить (+) / продать (−)
    price           double precision,                  -- close свечи
    note            text,
    created_at      timestamptz NOT NULL DEFAULT now(),
    UNIQUE (robot_id, bar_ts)
);

CREATE TABLE IF NOT EXISTS robot_orders (
    id              bigserial PRIMARY KEY,
    robot_id        integer REFERENCES robots (id) ON DELETE SET NULL,
    signal_id       bigint REFERENCES robot_signals (id) ON DELETE SET NULL,
    broker_id       smallint NOT NULL REFERENCES brokers (id),
    account_id      text NOT NULL,
    sandbox         boolean NOT NULL,
    instrument_id   integer NOT NULL REFERENCES instruments (id),
    client_order_id uuid NOT NULL UNIQUE,              -- ключ идемпотентности для брокера
    order_id        text,                              -- id заявки у брокера
    direction       text NOT NULL CHECK (direction IN ('buy', 'sell')),
    lots            integer NOT NULL,
    lots_executed   integer NOT NULL DEFAULT 0,
    status          text NOT NULL,                     -- new, fill, partiallyfill, rejected, cancelled, error
    executed_price  double precision,
    total_amount    double precision,
    commission      double precision,
    error           text,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS robot_orders_open_idx ON robot_orders (status) WHERE status IN ('new', 'partiallyfill');

-- ── Представление для выгрузки: свечи с тикером, брокером и биржей ───────────
CREATE OR REPLACE VIEW candles_full AS
SELECT c.ts, c.tf, i.ticker, i.class_code, i.uid AS instrument_uid, b.code AS broker, e.code AS exchange,
       c.open, c.high, c.low, c.close, c.volume, c.volume * coalesce(i.lot, 1) AS volume_shares,
       c.volume_buy, c.volume_sell, i.currency, c.instrument_id
FROM candles c
JOIN instruments i ON i.id = c.instrument_id
JOIN brokers b ON b.id = i.broker_id
LEFT JOIN exchanges e ON e.id = i.exchange_id;
