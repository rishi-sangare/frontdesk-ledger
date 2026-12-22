-- What happened on the latest call, and where it is recorded.
--
-- Read-only: every query here only reads. Run them in pgAdmin's Query Tool, one at a time:
-- put the cursor in a query, select it, press F5.
--
-- Every query looks at the same call: the newest one, test calls included. A call that never
-- connected (no sound, no tool used) is skipped. Make a new call and every query moves to it.
-- To look at one particular call instead, replace the whole  with last as (...)  block with
--     with last as (select 'call_...'::text as call_id)
--
-- No names, phone numbers or addresses are selected, so these are safe to share on screen.


-- 0. The last ten calls at a glance --------------------------------------------------------
select c.call_id,
       c.tenant_id                                   as company,
       c.channel,
       c.origin,
       c.fault                                       as break_chosen,
       c.started_at at time zone 'Asia/Kolkata'      as started_india_time,
       round(c.duration_ms / 1000.0)                 as seconds,
       c.cost_cents                                  as cents,
       (select string_agg(distinct v.verdict, ', ') from ledger.verdicts v where v.call_id = c.call_id) as checker_found,
       (select string_agg(b.ref || ' ' || b.status, ', ') from ops.bookings b where b.call_id = c.call_id) as bookings
from ops.calls c
order by c.created_at desc
limit 10;


-- 1. The call ---------------------------------------------------------------------------------
-- extraction = what Retell understood from the conversation after it ended.
with last as (
  select c.call_id from ops.calls c
  where c.duration_ms > 0 or c.ended_at is null
     or exists (select 1 from ops.tool_calls t where t.call_id = c.call_id)
  order by c.created_at desc limit 1)
select c.call_id, c.tenant_id as company, c.channel, c.origin, c.fault as break_chosen,
       c.started_at at time zone 'Asia/Kolkata' as started_india_time,
       round(c.duration_ms / 1000.0) as seconds, c.disconnection_reason as how_it_ended,
       c.cost_cents as cents, c.latency, c.extraction
from ops.calls c join last using (call_id);


-- 2. What Retell sent us, in order (started, ended, analysed) ----------------------------------
with last as (
  select c.call_id from ops.calls c
  where c.duration_ms > 0 or c.ended_at is null
     or exists (select 1 from ops.tool_calls t where t.call_id = c.call_id)
  order by c.created_at desc limit 1)
select e.event, e.received_at at time zone 'Asia/Kolkata' as received_india_time
from ops.call_events e join last using (call_id)
order by e.received_at;


-- 3. Every tool the agent used, and what the database answered --------------------------------
-- say = the sentence the agent was given to read out. ok = false means it may not confirm anything.
with last as (
  select c.call_id from ops.calls c
  where c.duration_ms > 0 or c.ended_at is null
     or exists (select 1 from ops.tool_calls t where t.call_id = c.call_id)
  order by c.created_at desc limit 1)
select t.created_at at time zone 'Asia/Kolkata' as at_india_time,
       t.tool, t.result_code, t.ok, t.ms as milliseconds, t.say
from ops.tool_calls t join last using (call_id)
order by t.id;


-- 4. The visit booked on this call, as it stands now -------------------------------------------
-- break_applied shows which break touched it, if any.
with last as (
  select c.call_id from ops.calls c
  where c.duration_ms > 0 or c.ended_at is null
     or exists (select 1 from ops.tool_calls t where t.call_id = c.call_id)
  order by c.created_at desc limit 1)
select b.ref, b.status, b.crew_id as crew, b.job_type,
       lower(b.during) at time zone tn.timezone as starts_local,
       upper(b.during) at time zone tn.timezone as ends_local,
       b.fault as break_applied,
       b.created_at at time zone 'Asia/Kolkata' as booked_india_time,
       b.updated_at at time zone 'Asia/Kolkata' as last_changed_india_time,
       b.cancelled_at at time zone 'Asia/Kolkata' as cancelled_india_time
from ops.bookings b join last using (call_id)
join ops.tenants tn on tn.id = b.tenant_id
order by b.id;


-- 5. What the caller was told, and what the checker found --------------------------------------
-- kept = it exists. broken = it does not. mismatch = it differs. repaired = fixed and seen again.
with last as (
  select c.call_id from ops.calls c
  where c.duration_ms > 0 or c.ended_at is null
     or exists (select 1 from ops.tool_calls t where t.call_id = c.call_id)
  order by c.created_at desc limit 1)
select cl.kind as promise, cl.source as heard_from, cl.stated as what_was_said,
       v.verdict, v.reason, v.created_at at time zone 'Asia/Kolkata' as checked_india_time
from ledger.claims cl join last using (call_id)
join ledger.verdicts v on v.claim_id = cl.id
order by v.id;


-- 6. Anything that broke, and every repair step ------------------------------------------------
with last as (
  select c.call_id from ops.calls c
  where c.duration_ms > 0 or c.ended_at is null
     or exists (select 1 from ops.tool_calls t where t.call_id = c.call_id)
  order by c.created_at desc limit 1)
select i.id as incident, i.kind, i.summary, i.status, i.outcome,
       s.step, s.detail, s.at at time zone 'Asia/Kolkata' as at_india_time
from ops.incidents i join last using (call_id)
left join ops.incident_events s on s.incident_id = i.id
order by i.id, s.id;


-- 7. Work left for a person ---------------------------------------------------------------------
with last as (
  select c.call_id from ops.calls c
  where c.duration_ms > 0 or c.ended_at is null
     or exists (select 1 from ops.tool_calls t where t.call_id = c.call_id)
  order by c.created_at desc limit 1)
select k.kind, k.urgency, k.summary, k.due_at at time zone 'Asia/Kolkata' as due_india_time, k.done_at
from ops.tasks k join last using (call_id)
order by k.id;


-- 8. Copies to Google Calendar and the Sheet ---------------------------------------------------
-- done = Google read back the same reference and time. readback = what Google said it holds.
with last as (
  select c.call_id from ops.calls c
  where c.duration_ms > 0 or c.ended_at is null
     or exists (select 1 from ops.tool_calls t where t.call_id = c.call_id)
  order by c.created_at desc limit 1)
select b.ref, o.kind as copy_to, o.action, o.status, o.attempts, o.last_error,
       o.done_at at time zone 'Asia/Kolkata' as done_india_time, r.readback
from ops.bookings b join last using (call_id)
join ops.outbox o on o.booking_id = b.id
left join ops.receipts r on r.outbox_id = o.id
order by o.id;


-- 9. Follow-up texts, when the caller hung up without booking ----------------------------------
-- held_demo = written and saved, never sent. stop_reason says why a sequence stopped early.
with last as (
  select c.call_id from ops.calls c
  where c.duration_ms > 0 or c.ended_at is null
     or exists (select 1 from ops.tool_calls t where t.call_id = c.call_id)
  order by c.created_at desc limit 1)
select s.status as plan, s.step as texts_written, s.stop_reason,
       m.template, m.status, m.body, m.created_at at time zone 'Asia/Kolkata' as written_india_time
from ops.sequences s join last using (call_id)
left join ops.messages m on m.call_id = s.call_id and m.audience = 'customer'
order by m.id;


-- 10. When the checker looked at this call -----------------------------------------------------
with last as (
  select c.call_id from ops.calls c
  where c.duration_ms > 0 or c.ended_at is null
     or exists (select 1 from ops.tool_calls t where t.call_id = c.call_id)
  order by c.created_at desc limit 1)
select r.trigger, r.started_at at time zone 'Asia/Kolkata' as started_india_time,
       round(extract(epoch from r.ended_at - r.started_at) * 1000) as milliseconds, r.error
from ledger.reconcile_runs r join last using (call_id)
order by r.id;
