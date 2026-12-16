-- Bloomly 雲端版資料表（Supabase Postgres）。在 Supabase 後台 SQL Editor 執行一次即可。
-- 登入帳號由 Supabase Auth（auth.users）管理，這裡只存每個人的行事曆資料與稽核紀錄。
-- 安全設計：兩張表都開 RLS 且「不建任何 policy」→ 瀏覽器（anon／authenticated）完全讀不到；
-- 只有後端用 secret key（service_role）才能讀寫，而且後端一律帶 user_id 篩選，每個人只碰得到自己的資料。

-- 每個使用者一列：整份規劃資料（行程、目標、讀書時段、筆記、設定）存成一個 jsonb
create table if not exists public.planner_data (
  user_id    uuid primary key references auth.users (id) on delete cascade,
  data       jsonb not null,
  updated_at timestamptz not null default now()
);

-- 稽核紀錄：每次工具呼叫、Guard 判斷、Auditor 試算與驗證
create table if not exists public.audit_log (
  id          bigint generated always as identity primary key,
  user_id     uuid not null references auth.users (id) on delete cascade,
  created_at  timestamptz not null default now(),
  request_id  text not null,
  agent       text not null,
  action      text not null,
  decision    text not null,
  detail      text not null default '',
  args        jsonb,
  ms          integer,
  user_prompt text
);
create index if not exists audit_log_user_time on public.audit_log (user_id, created_at desc);

alter table public.planner_data enable row level security;
alter table public.audit_log enable row level security;

-- 只開給後端（service_role）；anon／authenticated 不給任何權限
revoke all on public.planner_data, public.audit_log from anon, authenticated;
grant select, insert, update, delete on public.planner_data, public.audit_log to service_role;
grant usage, select on sequence public.audit_log_id_seq to service_role;

-- 建專案時勾「自動開 RLS」會產生這個函式；它不該讓未登入／一般使用者從 API 呼叫
revoke execute on function public.rls_auto_enable() from public, anon, authenticated;

-- AI 用量：伺服器重開（雲端平台常常重開）後額度不會歸零
-- scope = 'global'：全站每天的 LLM 呼叫次數與 token；scope = 使用者 id：這個帳號每天的 AI 請求次數與 token
create table if not exists public.ai_usage (
  day        date not null,
  scope      text not null,
  calls      integer not null default 0,
  tokens     bigint not null default 0,
  updated_at timestamptz not null default now(),
  primary key (day, scope)
);
alter table public.ai_usage enable row level security;
revoke all on public.ai_usage from anon, authenticated;
grant select, insert, update on public.ai_usage to service_role;

-- 原子遞增（多個請求同時加也不會算錯）；只有後端能呼叫
create or replace function public.bump_ai_usage(p_day date, p_scope text, p_calls integer, p_tokens bigint)
returns void language sql security invoker set search_path = '' as $$
  insert into public.ai_usage (day, scope, calls, tokens) values (p_day, p_scope, p_calls, p_tokens)
  on conflict (day, scope) do update
    set calls = public.ai_usage.calls + excluded.calls,
        tokens = public.ai_usage.tokens + excluded.tokens,
        updated_at = now();
$$;
revoke execute on function public.bump_ai_usage(date, text, integer, bigint) from public, anon, authenticated;
grant execute on function public.bump_ai_usage(date, text, integer, bigint) to service_role;

-- 聊天紀錄：重新整理、換裝置、伺服器重開後還看得到之前的對話（追溯用）
-- 後端只保留 30 天、每人最近 200 則；設定頁可一鍵清除
create table if not exists public.chat_log (
  id          bigint generated always as identity primary key,
  user_id     uuid not null references auth.users (id) on delete cascade,
  created_at  timestamptz not null default now(),
  role        text not null check (role in ('user', 'bot')),
  text        text not null
);
create index if not exists chat_log_user_time on public.chat_log (user_id, created_at desc);
alter table public.chat_log enable row level security;
revoke all on public.chat_log from anon, authenticated;
grant select, insert, delete on public.chat_log to service_role;
grant usage, select on sequence public.chat_log_id_seq to service_role;
