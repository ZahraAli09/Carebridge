-- CareBridge database schema (version 2: intake form + doctor review)
--
-- Run in Supabase: SQL Editor -> New snippet -> paste ALL of this -> Run.
-- Safe on a new project AND on your existing one: it only adds tables/columns, copies your
-- existing cases into the new tables, and never deletes data. Running it twice is harmless.
--
-- Tables
--   cases           one row per consultation: status, urgency, AI + doctor decisions, times, full record
--   patient_intake  one row per consultation: the form answers (age, gender, complaint, duration, ...)
--   messages        one row per chat message, in order
--   doctor_reviews  one row per reviewed case: who reviewed, decision, what was sent, notes
-- Views
--   review_queue       cases waiting for a doctor, oldest first
--   conversation_view  each conversation as readable text
--   case_overview      everything about a case on one row

-- =========================================================================================
-- 1. cases
-- =========================================================================================
create table if not exists public.cases (
  case_id          text primary key,
  status           text,          -- intake | escalated | pending_review | human_reviewed | ai_reviewed | error
  review_mode      text,          -- human | ai
  chief_complaint  text,
  created_at       timestamptz not null default now(),
  updated_at       timestamptz not null default now(),
  data             jsonb not null -- full record: profile, transcript, sources, draft, AI check, review, final answer
);

-- new columns (added to existing tables too)
alter table public.cases add column if not exists urgency          text;        -- emergency | urgent | routine | self_care
alter table public.cases add column if not exists ai_decision      text;        -- approved | modified | rejected (AI safety check)
alter table public.cases add column if not exists doctor_decision  text;        -- approved | modified | rejected (doctor)
alter table public.cases add column if not exists reviewer_name    text;
alter table public.cases add column if not exists reviewed_at      timestamptz;
alter table public.cases add column if not exists red_flags        text;        -- why an emergency was triggered
alter table public.cases add column if not exists total_seconds    numeric;     -- time to prepare the assessment

create index if not exists cases_updated_idx on public.cases (updated_at desc);
create index if not exists cases_status_idx  on public.cases (status);

-- =========================================================================================
-- 2. patient_intake  (the form)
-- =========================================================================================
create table if not exists public.patient_intake (
  case_id           text primary key references public.cases(case_id) on delete cascade,
  age               int,
  sex               text,
  pregnancy_status  text,
  chief_complaint   text,
  symptoms          text[],
  duration          text,
  severity          text,
  conditions        text[],        -- long-term conditions
  medications       text[],
  allergies         text[],
  updated_at        timestamptz not null default now()
);

-- =========================================================================================
-- 3. messages  (every chat message)
-- =========================================================================================
create table if not exists public.messages (
  id          bigint generated always as identity primary key,
  case_id     text not null references public.cases(case_id) on delete cascade,
  seq         int  not null,                  -- order within the conversation
  role        text not null check (role in ('user', 'assistant')),
  content     text not null,
  created_at  timestamptz not null default now(),
  unique (case_id, seq)
);
create index if not exists messages_case_idx on public.messages (case_id, seq);

-- =========================================================================================
-- 4. doctor_reviews
-- =========================================================================================
create table if not exists public.doctor_reviews (
  case_id           text primary key references public.cases(case_id) on delete cascade,
  reviewer_name     text not null,
  decision          text not null check (decision in ('approved', 'modified', 'rejected')),
  urgency           text,
  summary           text,
  patient_note      text,          -- shown to the patient
  internal_notes    text,          -- NOT shown to the patient
  assessment        jsonb,         -- exactly what the doctor approved (conditions, advice, medicines, doses, ...)
  ai_decision       text,          -- what the AI safety check said, for comparison
  ai_safety_issues  jsonb,
  reviewed_at       timestamptz not null default now()
);
create index if not exists doctor_reviews_time_idx on public.doctor_reviews (reviewed_at desc);

-- =========================================================================================
-- 5. Security: health data. RLS on with NO policies = the public "anon" key can read/write nothing.
--    The app's server uses the service_role key, which bypasses RLS.
-- =========================================================================================
alter table public.cases          enable row level security;
alter table public.patient_intake enable row level security;
alter table public.messages       enable row level security;
alter table public.doctor_reviews enable row level security;

-- =========================================================================================
-- 6. Copy existing cases into the new columns / tables (only fills what's missing)
-- =========================================================================================
create or replace function public._cb_text_array(j jsonb) returns text[] language sql immutable
set search_path = '' as $$
  select case
    when j is null or jsonb_typeof(j) = 'null' then null
    when jsonb_typeof(j) = 'array' then array(select jsonb_array_elements_text(j))
    else array[j #>> '{}']
  end
$$;

update public.cases c set
  urgency = coalesce(c.urgency, c.data #>> '{final_view,urgency}',
                     c.data #>> '{ai_review,revised_assessment,urgency}', c.data #>> '{draft_assessment,urgency}'),
  ai_decision     = coalesce(c.ai_decision, c.data #>> '{ai_review,decision}'),
  doctor_decision = coalesce(c.doctor_decision, c.data #>> '{human_review,decision}'),
  reviewer_name   = coalesce(c.reviewer_name, c.data #>> '{human_review,reviewer}'),
  reviewed_at     = coalesce(c.reviewed_at, nullif(c.data #>> '{human_review,reviewed_at}', '')::timestamptz),
  red_flags       = coalesce(c.red_flags, (select string_agg(f ->> 'reason', '; ')
                                           from jsonb_array_elements(coalesce(c.data -> 'red_flags', '[]'::jsonb)) f)),
  total_seconds   = coalesce(c.total_seconds, nullif(c.data #>> '{timings,total}', '')::numeric);

insert into public.patient_intake (case_id, age, sex, pregnancy_status, chief_complaint, symptoms, duration,
                                   severity, conditions, medications, allergies)
select c.case_id,
       nullif(substring(c.data #>> '{profile,age}' from '^\s*(\d{1,3})'), '')::int,   -- "30", 30 or "30 years" -> 30
       c.data #>> '{profile,sex}', c.data #>> '{profile,pregnancy_status}', c.data #>> '{profile,chief_complaint}',
       public._cb_text_array(c.data #> '{profile,symptoms}'), c.data #>> '{profile,duration}',
       c.data #>> '{profile,severity}', public._cb_text_array(c.data #> '{profile,medical_history}'),
       public._cb_text_array(c.data #> '{profile,current_medications}'), public._cb_text_array(c.data #> '{profile,allergies}')
from public.cases c
where c.data ? 'profile' and coalesce(c.data #>> '{profile,chief_complaint}', '') <> ''
on conflict (case_id) do nothing;

insert into public.doctor_reviews (case_id, reviewer_name, decision, urgency, summary, patient_note, internal_notes,
                                   assessment, ai_decision, ai_safety_issues, reviewed_at)
select c.case_id, c.data #>> '{human_review,reviewer}', c.data #>> '{human_review,decision}',
       c.data #>> '{human_review,revised_assessment,urgency}', c.data #>> '{human_review,revised_assessment,summary}',
       c.data #>> '{human_review,patient_note}', c.data #>> '{human_review,notes}',
       c.data #> '{human_review,revised_assessment}', c.data #>> '{ai_review,decision}', c.data #> '{ai_review,safety_issues}',
       coalesce(nullif(c.data #>> '{human_review,reviewed_at}', '')::timestamptz, c.updated_at)
from public.cases c
where c.data ? 'human_review' and c.data #>> '{human_review,decision}' in ('approved', 'modified', 'rejected')
  and coalesce(c.data #>> '{human_review,reviewer}', '') <> ''
on conflict (case_id) do nothing;

-- =========================================================================================
-- 7. Views (dropped and recreated so their columns can change)
-- =========================================================================================
drop view if exists public.review_queue;
drop view if exists public.conversation_view;
drop view if exists public.case_overview;

create view public.review_queue with (security_invoker = true) as
select c.case_id, c.created_at, round(extract(epoch from now() - c.created_at) / 60) as waiting_minutes,
       i.age, i.sex, coalesce(c.chief_complaint, i.chief_complaint) as chief_complaint, c.urgency, c.ai_decision
from public.cases c
left join public.patient_intake i on i.case_id = c.case_id
where c.status = 'pending_review'
order by c.created_at;

create view public.conversation_view with (security_invoker = true) as
select c.case_id, c.status, c.chief_complaint, c.created_at,
       count(m.id) as message_count,
       string_agg(upper(m.role) || ': ' || m.content, E'\n\n' order by m.seq) as conversation
from public.cases c
left join public.messages m on m.case_id = c.case_id
group by c.case_id;

create view public.case_overview with (security_invoker = true) as
select c.case_id, c.created_at, c.status, c.urgency,
       i.age, i.sex, i.pregnancy_status, coalesce(c.chief_complaint, i.chief_complaint) as chief_complaint,
       i.duration, i.severity,
       i.conditions, i.medications, i.allergies,
       c.ai_decision, d.decision as doctor_decision, d.reviewer_name, d.reviewed_at,
       round(extract(epoch from d.reviewed_at - c.created_at) / 60) as minutes_to_review,
       d.patient_note, d.internal_notes, c.red_flags, c.total_seconds
from public.cases c
left join public.patient_intake i on i.case_id = c.case_id
left join public.doctor_reviews d on d.case_id = c.case_id
order by c.created_at desc;