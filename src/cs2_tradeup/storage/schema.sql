-- CS2 Trade-Up Forge 可备份 SQLite 业务库 DDL
-- 严格保留《重构数据层》第四节七张逻辑表职责，并分离四类时间戳：
-- 行情采集时间 (quoted_at)、库存观察时间 (observed_at)、采购时间 (adopted_at)、成交时间 (settled_at)

PRAGMA foreign_keys = ON;

-- 元数据表：校验加载的五张 CSV 静态字典版本指纹，防止跨版本数据得出矛盾结果
CREATE TABLE IF NOT EXISTS dictionary_meta (
    fingerprint TEXT PRIMARY KEY,
    loaded_at TEXT NOT NULL,
    file_hashes_json TEXT NOT NULL,
    row_counts_json TEXT NOT NULL
);

-- 逻辑表 1：饰品数据表（单款字典主表 + 平台分时报价表）
CREATE TABLE IF NOT EXISTS catalog_items (
    sku_id TEXT PRIMARY KEY,
    dict_key TEXT NOT NULL,
    item_type TEXT NOT NULL,
    category TEXT NOT NULL,
    nickname TEXT NOT NULL,
    exterior TEXT,
    rarity TEXT NOT NULL,
    collection TEXT NOT NULL,
    is_vanilla INTEGER NOT NULL,
    raw_min_float TEXT,
    raw_max_float TEXT,
    canonical_min_float TEXT,
    canonical_max_float TEXT,
    float_mismatch INTEGER NOT NULL DEFAULT 0,
    full_name TEXT NOT NULL,
    market_hash_name TEXT NOT NULL,
    csqaq_goods TEXT NOT NULL,
    buff_goods TEXT NOT NULL,
    uu_goods TEXT NOT NULL,
    c5_goods TEXT NOT NULL,
    eco_goods TEXT NOT NULL,
    is_buff_only INTEGER NOT NULL DEFAULT 0,
    remark TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS item_price_quotes (
    quote_id INTEGER PRIMARY KEY AUTOINCREMENT,
    sku_id TEXT NOT NULL REFERENCES catalog_items(sku_id),
    platform TEXT NOT NULL,
    quoted_at TEXT NOT NULL,
    lowest_ask TEXT,
    highest_bid TEXT,
    on_sale_count INTEGER,
    buy_order_count INTEGER,
    recent_turnover INTEGER,
    currency TEXT NOT NULL DEFAULT 'CNY',
    quote_status TEXT NOT NULL DEFAULT 'ok',
    data_source TEXT NOT NULL,
    extra_note TEXT NOT NULL DEFAULT '',
    -- 在售量为 0 时最低在售价必须留空
    CHECK (on_sale_count IS NULL OR on_sale_count > 0 OR lowest_ask IS NULL)
);

CREATE INDEX IF NOT EXISTS idx_quotes_sku_plat_time
    ON item_price_quotes(sku_id, platform, quoted_at DESC);

-- 逻辑表 2：条件状态表（一次筛选条件不可变快照）
CREATE TABLE IF NOT EXISTS filter_conditions (
    condition_id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    max_total_cost TEXT,
    max_cash_topup TEXT,
    min_breakeven_prob TEXT,
    min_expected_profit TEXT,
    min_roi TEXT,
    rarity TEXT,
    category TEXT,
    target_exterior TEXT,
    collections_json TEXT NOT NULL DEFAULT '[]',
    pricing_platform TEXT NOT NULL,
    seller_fee_rate TEXT NOT NULL,
    sort_by TEXT NOT NULL DEFAULT 'expected_net_profit',
    notes TEXT NOT NULL DEFAULT ''
);

-- 逻辑表 3：库存单件表（按快照、来源、账号、游戏上下文和资产编号区分实物）
CREATE TABLE IF NOT EXISTS inventory_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    snapshot_id TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    source TEXT NOT NULL,
    account_id TEXT NOT NULL,
    context_id TEXT NOT NULL,
    asset_id TEXT NOT NULL,
    sku_id TEXT,
    dict_key TEXT,
    full_name TEXT NOT NULL DEFAULT '',
    paint_seed INTEGER,
    paint_wear_hex TEXT,
    paint_wear_decimal TEXT,
    tradable INTEGER,
    tradable_after TEXT,
    acquired_cost TEXT,
    source_verified INTEGER NOT NULL DEFAULT 1,
    missing_in_latest INTEGER NOT NULL DEFAULT 0,
    eligibility_code TEXT NOT NULL,
    eligibility_reason TEXT NOT NULL,
    previous_asset_ref TEXT,
    UNIQUE(snapshot_id, source, account_id, context_id, asset_id)
);

CREATE INDEX IF NOT EXISTS idx_inv_snapshot
    ON inventory_items(snapshot_id, eligibility_code);

-- 逻辑表 4：候选配方表（绑定条件快照、字典版本与生成时间，版本冻结不可改写）
CREATE TABLE IF NOT EXISTS candidate_recipes (
    candidate_id TEXT PRIMARY KEY,
    search_id TEXT NOT NULL,
    condition_id TEXT NOT NULL REFERENCES filter_conditions(condition_id),
    recipe_version_id TEXT NOT NULL UNIQUE,
    dict_fingerprint TEXT NOT NULL,
    generated_at TEXT NOT NULL,
    contract_type TEXT NOT NULL,
    input_rarity TEXT NOT NULL,
    output_rarity TEXT NOT NULL,
    output_category TEXT NOT NULL,
    avg_normalized_wear TEXT,
    total_cost TEXT NOT NULL,
    owned_cost TEXT NOT NULL,
    cash_topup_needed TEXT NOT NULL,
    pricing_platform TEXT NOT NULL,
    seller_fee_rate TEXT NOT NULL,
    quote_timestamp_ref TEXT,
    expected_net_payout TEXT,
    expected_net_profit TEXT,
    roi TEXT,
    breakeven_prob TEXT,
    unpriced_prob TEXT NOT NULL,
    complete_pricing INTEGER NOT NULL,
    cooldown_unlock_at TEXT,
    estimated_exit_days INTEGER,
    pending_verify INTEGER NOT NULL DEFAULT 0,
    warnings_json TEXT NOT NULL DEFAULT '[]'
);

-- 逻辑表 5：配方材料需求表（归属配方版本，件数合计严格为 10 或 5）
CREATE TABLE IF NOT EXISTS recipe_requirements (
    recipe_version_id TEXT NOT NULL REFERENCES candidate_recipes(recipe_version_id),
    req_line_no INTEGER NOT NULL,
    collection TEXT NOT NULL,
    dict_key TEXT NOT NULL,
    sku_id TEXT,
    required_count INTEGER NOT NULL,
    owned_count INTEGER NOT NULL,
    need_buy_count INTEGER NOT NULL,
    max_wear_limit TEXT,
    sample_wears_json TEXT NOT NULL DEFAULT '[]',
    reference_unit_price TEXT,
    reference_platform TEXT,
    reference_quoted_at TEXT,
    PRIMARY KEY (recipe_version_id, req_line_no)
);

-- 逻辑表 6：配方可能产物表（归属配方版本，保留来源贡献、总概率、磨损与当时参考报价）
CREATE TABLE IF NOT EXISTS recipe_outcomes (
    recipe_version_id TEXT NOT NULL REFERENCES candidate_recipes(recipe_version_id),
    outcome_key TEXT NOT NULL,
    sku_id TEXT,
    display_name TEXT NOT NULL,
    source_contributions_json TEXT NOT NULL,
    probability_num INTEGER NOT NULL,
    probability_den INTEGER NOT NULL,
    probability_pct TEXT NOT NULL,
    predicted_wear TEXT,
    exterior TEXT,
    reference_ask_price TEXT,
    seller_fee_rate TEXT NOT NULL,
    net_payout TEXT,
    reference_platform TEXT,
    reference_quoted_at TEXT,
    on_sale_count INTEGER,
    recent_turnover INTEGER,
    is_priced INTEGER NOT NULL,
    PRIMARY KEY (recipe_version_id, outcome_key)
);

-- 逻辑表 7：采购清单表（同一配方可分多次采纳各自保留版本，单件实物唯一有效占用）
CREATE TABLE IF NOT EXISTS purchase_orders (
    order_id TEXT PRIMARY KEY,
    recipe_version_id TEXT NOT NULL REFERENCES candidate_recipes(recipe_version_id),
    adopted_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    frozen_total_cost TEXT NOT NULL,
    frozen_cash_topup TEXT NOT NULL,
    frozen_expected_profit TEXT,
    frozen_breakeven_prob TEXT,
    frozen_quote_time TEXT,
    actual_paid_total TEXT,
    actual_outcome_sku_id TEXT,
    actual_outcome_wear TEXT,
    settled_at TEXT,
    actual_selling_fee TEXT,
    actual_net_proceeds TEXT,
    review_notes TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS purchase_asset_claims (
    claim_id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id TEXT NOT NULL REFERENCES purchase_orders(order_id),
    snapshot_id TEXT NOT NULL,
    source TEXT NOT NULL,
    account_id TEXT NOT NULL,
    context_id TEXT NOT NULL,
    asset_id TEXT NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 1
);

-- 每件实物在同一时刻只能被一笔有效采购单占用
CREATE UNIQUE INDEX IF NOT EXISTS idx_unique_active_asset_claim
    ON purchase_asset_claims(source, account_id, context_id, asset_id)
    WHERE is_active = 1;

-- ======================================================================
-- 二期扩展表：跨平台单件挂单深度快照、多层汰换树计划、决策节点与槽位采购分配
-- ======================================================================

-- 二期扩展表 1：多平台单件挂单深度快照（BUFF / UU / C5 / ECO）
CREATE TABLE IF NOT EXISTS platform_market_listings (
    listing_uid TEXT PRIMARY KEY,
    snapshot_id TEXT NOT NULL,
    sku_id TEXT NOT NULL,
    platform TEXT NOT NULL,
    exact_wear TEXT,
    unit_price TEXT NOT NULL,
    available_qty INTEGER NOT NULL DEFAULT 1,
    buyer_fee_rate TEXT NOT NULL DEFAULT '0',
    seller_fee_rate TEXT NOT NULL DEFAULT '0.025',
    recent_turnover INTEGER,
    observed_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_platform_listings_lookup
    ON platform_market_listings(snapshot_id, sku_id, platform, unit_price);

-- 二期扩展表 2：多层汰换树全局规划主表
CREATE TABLE IF NOT EXISTS tradeup_tree_plans (
    plan_id TEXT PRIMARY KEY,
    direction TEXT NOT NULL,
    dict_fingerprint TEXT NOT NULL,
    expected_total_cost TEXT NOT NULL,
    expected_net_payout TEXT NOT NULL,
    expected_net_profit TEXT NOT NULL,
    peak_cash_required TEXT NOT NULL,
    expected_lockup_days TEXT NOT NULL,
    annualized_turnover_roi TEXT,
    breakeven_max_drawdown_pct TEXT,
    strategy_flip_drawdown_pct TEXT,
    stress_scenarios_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL
);

-- 二期扩展表 3：汰换树分支节点与四维价值决策表
CREATE TABLE IF NOT EXISTS tradeup_tree_nodes (
    plan_id TEXT NOT NULL REFERENCES tradeup_tree_plans(plan_id) ON DELETE CASCADE,
    node_id TEXT NOT NULL,
    parent_node_id TEXT,
    depth INTEGER NOT NULL,
    dict_key TEXT NOT NULL,
    exact_wear_decimal TEXT,
    reach_prob_num INTEGER NOT NULL,
    reach_prob_den INTEGER NOT NULL,
    sell_value TEXT,
    substitute_value TEXT,
    craft_value TEXT,
    hold_value TEXT,
    chosen_action TEXT NOT NULL,
    node_peak_cash TEXT NOT NULL DEFAULT '0',
    PRIMARY KEY (plan_id, node_id)
);

-- 二期扩展表 4：槽位跨平台最优采购分配与单件最高出价记录表
CREATE TABLE IF NOT EXISTS tradeup_sourcing_allocations (
    plan_id TEXT NOT NULL REFERENCES tradeup_tree_plans(plan_id) ON DELETE CASCADE,
    node_id TEXT NOT NULL,
    slot_no INTEGER NOT NULL,
    source_type TEXT NOT NULL,
    platform TEXT,
    asset_id TEXT,
    listing_uid TEXT,
    exact_wear TEXT,
    current_price TEXT NOT NULL,
    max_acceptable_bid TEXT,
    decision_tag TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (plan_id, node_id, slot_no)
);

-- ======================================================================
-- 三期实盘接入表：大商库存监控契约、四平台分表动态价位、跨平台最低价索引与大盘情绪
-- ======================================================================

-- 大商库存监控账号主表（供后续 REA 采集器或 CSQAQ 任务写入）
CREATE TABLE IF NOT EXISTS whale_inventory_accounts (
    whale_id TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    steam_id TEXT NOT NULL DEFAULT '',
    source_provider TEXT NOT NULL DEFAULT 'external_rea',
    tags_json TEXT NOT NULL DEFAULT '[]',
    enabled INTEGER NOT NULL DEFAULT 1,
    last_synced_at TEXT,
    notes TEXT NOT NULL DEFAULT ''
);

-- 大商库存单件与异动快照表
CREATE TABLE IF NOT EXISTS whale_inventory_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    snapshot_id TEXT NOT NULL,
    whale_id TEXT NOT NULL REFERENCES whale_inventory_accounts(whale_id) ON DELETE CASCADE,
    observed_at TEXT NOT NULL,
    asset_id TEXT NOT NULL,
    sku_id TEXT,
    dict_key TEXT,
    full_name TEXT NOT NULL DEFAULT '',
    paint_wear_decimal TEXT,
    estimated_unit_price TEXT,
    quantity INTEGER NOT NULL DEFAULT 1,
    change_type TEXT NOT NULL DEFAULT 'hold',
    UNIQUE(snapshot_id, whale_id, asset_id)
);

CREATE INDEX IF NOT EXISTS idx_whale_items_lookup
    ON whale_inventory_items(whale_id, observed_at DESC, sku_id);

-- 四张分平台最新动态价位表（BUFF / 悠悠有品 / C5GAME / ECO）
CREATE TABLE IF NOT EXISTS price_quotes_buff (
    sku_id TEXT PRIMARY KEY,
    lowest_ask TEXT,
    highest_bid TEXT,
    on_sale_count INTEGER,
    buy_order_count INTEGER,
    recent_turnover INTEGER,
    spread_abs TEXT,
    spread_pct TEXT,
    instant_exit_net TEXT,
    quoted_at TEXT NOT NULL,
    quote_status TEXT NOT NULL DEFAULT 'ok',
    data_source TEXT NOT NULL DEFAULT 'csqaq_api'
);

CREATE TABLE IF NOT EXISTS price_quotes_uu (
    sku_id TEXT PRIMARY KEY,
    lowest_ask TEXT,
    highest_bid TEXT,
    on_sale_count INTEGER,
    buy_order_count INTEGER,
    recent_turnover INTEGER,
    spread_abs TEXT,
    spread_pct TEXT,
    instant_exit_net TEXT,
    quoted_at TEXT NOT NULL,
    quote_status TEXT NOT NULL DEFAULT 'ok',
    data_source TEXT NOT NULL DEFAULT 'csqaq_api'
);

CREATE TABLE IF NOT EXISTS price_quotes_c5 (
    sku_id TEXT PRIMARY KEY,
    lowest_ask TEXT,
    highest_bid TEXT,
    on_sale_count INTEGER,
    buy_order_count INTEGER,
    recent_turnover INTEGER,
    spread_abs TEXT,
    spread_pct TEXT,
    instant_exit_net TEXT,
    quoted_at TEXT NOT NULL,
    quote_status TEXT NOT NULL DEFAULT 'ok',
    data_source TEXT NOT NULL DEFAULT 'csqaq_api'
);

CREATE TABLE IF NOT EXISTS price_quotes_eco (
    sku_id TEXT PRIMARY KEY,
    lowest_ask TEXT,
    highest_bid TEXT,
    on_sale_count INTEGER,
    buy_order_count INTEGER,
    recent_turnover INTEGER,
    spread_abs TEXT,
    spread_pct TEXT,
    instant_exit_net TEXT,
    quoted_at TEXT NOT NULL,
    quote_status TEXT NOT NULL DEFAULT 'ok',
    data_source TEXT NOT NULL DEFAULT 'csqaq_api'
);

-- 跨平台最低价选材与最优退出聚合索引（冷热分层 hot_tier: hot / warm / cold）
CREATE TABLE IF NOT EXISTS cross_platform_best_prices (
    sku_id TEXT PRIMARY KEY,
    best_buy_platform TEXT,
    best_buy_price TEXT,
    best_sell_platform TEXT,
    best_sell_net TEXT,
    best_instant_bid_platform TEXT,
    best_instant_bid_net TEXT,
    exit_discount_pct TEXT,
    hot_tier TEXT NOT NULL DEFAULT 'cold',
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_cross_best_tier
    ON cross_platform_best_prices(hot_tier, best_buy_platform);

-- 大盘市场情绪快照表（CSQAQ api-187131779）
CREATE TABLE IF NOT EXISTS market_sentiment_snapshots (
    snapshot_id TEXT PRIMARY KEY,
    observed_at TEXT NOT NULL,
    main_index_name TEXT NOT NULL,
    main_index_value TEXT NOT NULL,
    main_chg_rate TEXT NOT NULL,
    sentiment_regime TEXT NOT NULL,
    sentiment_score TEXT NOT NULL,
    sub_indices_json TEXT NOT NULL DEFAULT '[]',
    raw_source TEXT NOT NULL DEFAULT 'csqaq_api'
);

-- 闭环执行层：采纳配方后锁定的真实单件挂单（精确到 sell_order_id + 16位原始磨损 + BUFF 关注状态）
CREATE TABLE IF NOT EXISTS order_locked_listings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id TEXT NOT NULL,
    slot_no INTEGER NOT NULL,
    sku_id TEXT NOT NULL,
    dict_key TEXT NOT NULL,
    platform TEXT NOT NULL DEFAULT 'BUFF',
    goods_id TEXT,
    sell_order_id TEXT NOT NULL,
    asset_id TEXT,
    seller_user_id TEXT,
    exact_wear TEXT,
    paint_seed INTEGER,
    listing_price TEXT,
    max_acceptable_bid TEXT,
    target_wear_max TEXT,
    watch_status TEXT NOT NULL DEFAULT 'LOCKED', -- LOCKED / FOLLOWED / PURCHASED / VERIFIED / FAILED / CANCELLED
    follow_error TEXT,
    locked_at TEXT NOT NULL,
    followed_at TEXT,
    UNIQUE(order_id, slot_no)
);

CREATE INDEX IF NOT EXISTS idx_locked_listings_order
    ON order_locked_listings(order_id, watch_status);

-- 闭环执行层：采购单 5 阶段流转与汰换产出/上架退出记录
CREATE TABLE IF NOT EXISTS order_execution_state (
    order_id TEXT PRIMARY KEY,
    stage TEXT NOT NULL DEFAULT 'FROZEN', -- FROZEN / LISTINGS_LOCKED / BUFF_FOLLOWED / PURCHASED_VERIFIED / CRAFTED / SOLD
    actual_outcome_sku_id TEXT,
    actual_outcome_name TEXT,
    actual_outcome_asset_id TEXT,
    actual_outcome_wear TEXT,
    actual_outcome_unlock_at TEXT,
    target_sell_platform TEXT,
    target_sell_price TEXT,
    actual_sell_net TEXT,
    notes TEXT,
    updated_at TEXT NOT NULL
);

-- 热集挂单深度缓存表（按需仅存候选/锁定配方目标磨损区间 Top 10 单件，带 TTL 过期淘汰）
CREATE TABLE IF NOT EXISTS hot_listing_depth_cache (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sku_id TEXT NOT NULL,
    platform TEXT NOT NULL,            -- BUFF / UU / C5 / ECO
    listing_id TEXT NOT NULL,
    exact_wear TEXT NOT NULL,
    price_cny TEXT NOT NULL,
    rank_no INTEGER NOT NULL DEFAULT 1,
    delivery_hint TEXT DEFAULT '',
    source_kind TEXT NOT NULL DEFAULT 'offline_html', -- live_api / offline_html
    fetched_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    UNIQUE(platform, sku_id, listing_id)
);

CREATE INDEX IF NOT EXISTS idx_hot_depth_sku_exp
    ON hot_listing_depth_cache(sku_id, platform, expires_at);

-- 后台同步游标与健康状态表（持久化，服务重启不重置）
CREATE TABLE IF NOT EXISTS sync_state (
    state_key TEXT PRIMARY KEY,
    state_value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- Firepulse 饰品 ID 缓存映射表（避免重复消耗 /v1/wiki/skin_search 配额）
CREATE TABLE IF NOT EXISTS firepulse_sku_map (
    sku_id TEXT PRIMARY KEY,
    firepulse_id TEXT NOT NULL,
    market_hash_name TEXT DEFAULT '',
    updated_at TEXT NOT NULL
);

-- 外部 API 每日调用配额账本（保护 Firepulse 5,000 次/天硬限额）
CREATE TABLE IF NOT EXISTS api_quota_ledger (
    provider TEXT NOT NULL,
    quota_date TEXT NOT NULL,
    calls_used INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (provider, quota_date)
);

-- M2 时序压缩归档表：按小时聚合四平台报价高低收与挂单/求购深度（替代无界全量追加膨胀）
CREATE TABLE IF NOT EXISTS quote_hourly_ohlc (
    sku_id TEXT NOT NULL,
    platform TEXT NOT NULL,
    hour_bucket TEXT NOT NULL,         -- YYYY-MM-DDTHH:00:00Z
    open_ask TEXT,
    min_ask TEXT,
    max_ask TEXT,
    close_ask TEXT,
    close_bid TEXT,
    on_sale_count INTEGER,
    buy_order_count INTEGER,
    sample_count INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (sku_id, platform, hour_bucket)
);

CREATE INDEX IF NOT EXISTS idx_hourly_ohlc_sku_time
    ON quote_hourly_ohlc(sku_id, platform, hour_bucket DESC);

-- CSQAQ 官方 OpenAPI 库存监控任务与 7 天三态异动聚合表（支撑 HOLD 潜伏因子可证伪校准）
CREATE TABLE IF NOT EXISTS whale_monitor_tasks (
    task_id INTEGER PRIMARY KEY,
    steam_id TEXT NOT NULL,
    steam_name TEXT NOT NULL DEFAULT '',
    item_count INTEGER NOT NULL DEFAULT 0,
    sum_value TEXT,
    traded_at TEXT,
    latest_snapshot_id INTEGER,
    subs_count INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS whale_sku_flow_7d (
    sku_id TEXT PRIMARY KEY,
    cd_recover_7d_qty INTEGER NOT NULL DEFAULT 0,
    storage_withdraw_7d_qty INTEGER NOT NULL DEFAULT 0,
    sell_or_store_7d_qty INTEGER NOT NULL DEFAULT 0,
    inferred_tradeup_burn_7d_qty INTEGER NOT NULL DEFAULT 0,
    whale_concentrated_holders INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
