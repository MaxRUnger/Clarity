-- Run once, as the postgres role, in the Supabase SQL editor.
-- Adds per-class Canvas letter points and keeps them across restore.

BEGIN;

ALTER TABLE public.classes
  ADD COLUMN canvas_letter_points jsonb NOT NULL
  DEFAULT '{"M":5,"P":2,"R":4,"RQ":3,"X":1,"A":0}'::jsonb;

ALTER TABLE public.classes
  ADD CONSTRAINT classes_canvas_letter_points_check
  CHECK (
    jsonb_typeof(canvas_letter_points) = 'object'
    AND canvas_letter_points ?& ARRAY['A','M','P','R','RQ','X']
    AND (canvas_letter_points->>'A') ~ '^(0|[1-9][0-9]?|100)$'
    AND (canvas_letter_points->>'M') ~ '^(0|[1-9][0-9]?|100)$'
    AND (canvas_letter_points->>'P') ~ '^(0|[1-9][0-9]?|100)$'
    AND (canvas_letter_points->>'R') ~ '^(0|[1-9][0-9]?|100)$'
    AND (canvas_letter_points->>'RQ') ~ '^(0|[1-9][0-9]?|100)$'
    AND (canvas_letter_points->>'X') ~ '^(0|[1-9][0-9]?|100)$'
  );

CREATE OR REPLACE FUNCTION public.restore_archived_class(p_archive_id uuid, p_instructor_id uuid, p_attempt_id uuid, p_expected jsonb)
 RETURNS jsonb
 LANGUAGE plpgsql
 SET search_path TO 'public'
AS $function$
declare
  v_archive public.archived_classes%rowtype;
  v_class public.classes%rowtype;
  v_class_id uuid;
  v_norm_name text; v_norm_days text; v_norm_section text;
  v_missing text;
  v_table text;
  v_staged_n bigint;
  v_counts jsonb;
begin
  delete from public.archive_restore_stage
  where created_at < now() - interval '1 hour' and attempt_id <> p_attempt_id;

  select * into v_archive from public.archived_classes
  where id = p_archive_id and instructor_id = p_instructor_id for update;
  if not found then raise exception 'This archive was not found.'; end if;
  if v_archive.snapshot_path is null then raise exception 'This archive is not restorable.'; end if;
  if v_archive.restored_at is not null then raise exception 'This archive has already been restored.'; end if;

  foreach v_table in array array['classes','learning_objectives','assignments','assignment_objectives',
      'enrollments','grades','homework_scores','assignment_hw_snapshots','free_passes','students'] loop
    select count(*) into v_staged_n from public.archive_restore_stage
    where attempt_id = p_attempt_id and table_name = v_table;
    if v_staged_n <> coalesce((p_expected ->> v_table)::bigint, 0) then
      raise exception 'The saved archive could not be read completely.';
    end if;
  end loop;
  if coalesce((p_expected ->> 'classes')::bigint, 0) <> 1 then
    raise exception 'This archive is not restorable.';
  end if;

  select (jsonb_populate_record(null::public.classes, row_data)).* into v_class
  from public.archive_restore_stage where attempt_id = p_attempt_id and table_name = 'classes';

  v_norm_name := lower(regexp_replace(trim(coalesce(v_class.name, '')), '\s+', ' ', 'g'));
  v_norm_days := lower(regexp_replace(trim(coalesce(v_class.days, '')), '\s+', ' ', 'g'));
  v_norm_section := lower(regexp_replace(trim(coalesce(v_class.section_number, '')), '\s+', ' ', 'g'));
  perform pg_advisory_xact_lock(hashtext('clarity-restore'),
    hashtext(p_instructor_id::text || '|' || v_norm_name || '|' || v_norm_days || '|' || v_norm_section));

  if exists (
    select 1 from public.classes live
    where live.instructor_id = p_instructor_id
      and lower(regexp_replace(trim(coalesce(live.name, '')), '\s+', ' ', 'g')) = v_norm_name
      and lower(regexp_replace(trim(coalesce(live.days, '')), '\s+', ' ', 'g')) = v_norm_days
      and lower(regexp_replace(trim(coalesce(live.section_number, '')), '\s+', ' ', 'g')) = v_norm_section
  ) then
    raise exception 'A class with this name, days, and section already exists. Archive or rename it first.';
  end if;

  select string_agg(coalesce(stu.row_data ->> 'full_name', m.sid), ', ' order by m.sid) into v_missing
  from (
    select distinct row_data ->> 'student_id' as sid
    from public.archive_restore_stage
    where attempt_id = p_attempt_id
      and table_name in ('enrollments','grades','homework_scores','assignment_hw_snapshots','free_passes')
      and nullif(btrim(row_data ->> 'student_id'), '') is not null
  ) m
  left join public.archive_restore_stage stu
    on stu.attempt_id = p_attempt_id and stu.table_name = 'students' and stu.row_data ->> 'id' = m.sid
  where not exists (select 1 from public.profiles p where p.id = m.sid::uuid);
  if v_missing is not null then
    raise exception 'A student in this archive no longer has a profile: %', v_missing;
  end if;

  create temp table map_lo (old_id uuid primary key, new_id uuid not null) on commit drop;
  create temp table map_assignment (old_id uuid primary key, new_id uuid not null) on commit drop;
  insert into map_lo select (row_data ->> 'id')::uuid, gen_random_uuid()
  from public.archive_restore_stage where attempt_id = p_attempt_id and table_name = 'learning_objectives';
  insert into map_assignment select (row_data ->> 'id')::uuid, gen_random_uuid()
  from public.archive_restore_stage where attempt_id = p_attempt_id and table_name = 'assignments';

  if exists (
    select 1 from public.archive_restore_stage s
    where s.attempt_id = p_attempt_id and s.table_name = 'assignment_objectives'
      and (not exists (select 1 from map_assignment where old_id = (s.row_data ->> 'assignment_id')::uuid)
        or not exists (select 1 from map_lo where old_id = (s.row_data ->> 'learning_objective_id')::uuid))
  ) or exists (
    select 1 from public.archive_restore_stage s
    where s.attempt_id = p_attempt_id and s.table_name = 'grades'
      and (not exists (select 1 from map_lo where old_id = (s.row_data ->> 'learning_objective_id')::uuid)
        or (nullif(btrim(s.row_data ->> 'assignment_id'), '') is not null
            and not exists (select 1 from map_assignment
                            where old_id = nullif(btrim(s.row_data ->> 'assignment_id'), '')::uuid)))
  ) or exists (
    select 1 from public.archive_restore_stage s
    where s.attempt_id = p_attempt_id and s.table_name = 'assignment_hw_snapshots'
      and not exists (select 1 from map_assignment
                      where old_id = (s.row_data ->> 'assignment_id')::uuid)
  ) then
    raise exception 'This archive is not restorable.';
  end if;

  v_class_id := gen_random_uuid();
  insert into public.classes
  select r.* from public.archive_restore_stage s
  cross join lateral jsonb_populate_record(null::public.classes,
    jsonb_build_object(
      'canvas_letter_points',
      '{"M":5,"P":2,"R":4,"RQ":3,"X":1,"A":0}'::jsonb
    ) || s.row_data || jsonb_build_object('id', v_class_id, 'instructor_id', p_instructor_id)) r
  where s.attempt_id = p_attempt_id and s.table_name = 'classes';

  insert into public.learning_objectives
  select r.* from public.archive_restore_stage s
  join map_lo m on m.old_id = (s.row_data ->> 'id')::uuid
  cross join lateral jsonb_populate_record(null::public.learning_objectives,
    s.row_data || jsonb_build_object('id', m.new_id, 'class_id', v_class_id)) r
  where s.attempt_id = p_attempt_id and s.table_name = 'learning_objectives';

  insert into public.assignments
  select r.* from public.archive_restore_stage s
  join map_assignment m on m.old_id = (s.row_data ->> 'id')::uuid
  cross join lateral jsonb_populate_record(null::public.assignments,
    s.row_data || jsonb_build_object('id', m.new_id, 'class_id', v_class_id)) r
  where s.attempt_id = p_attempt_id and s.table_name = 'assignments';

  insert into public.assignment_objectives
  select r.* from public.archive_restore_stage s
  join map_assignment ma on ma.old_id = (s.row_data ->> 'assignment_id')::uuid
  join map_lo ml on ml.old_id = (s.row_data ->> 'learning_objective_id')::uuid
  cross join lateral jsonb_populate_record(null::public.assignment_objectives,
    s.row_data || jsonb_build_object('assignment_id', ma.new_id, 'learning_objective_id', ml.new_id)) r
  where s.attempt_id = p_attempt_id and s.table_name = 'assignment_objectives';

  insert into public.enrollments
  select r.* from public.archive_restore_stage s
  cross join lateral jsonb_populate_record(null::public.enrollments,
    s.row_data || jsonb_build_object('id', gen_random_uuid(), 'class_id', v_class_id)) r
  where s.attempt_id = p_attempt_id and s.table_name = 'enrollments';

  insert into public.homework_scores
  select r.* from public.archive_restore_stage s
  left join map_assignment ma on ma.old_id::text = s.row_data ->> 'homework_group'
  cross join lateral jsonb_populate_record(null::public.homework_scores,
    s.row_data || jsonb_build_object('id', gen_random_uuid(), 'class_id', v_class_id,
      'homework_group', coalesce(ma.new_id::text, s.row_data ->> 'homework_group'))) r
  where s.attempt_id = p_attempt_id and s.table_name = 'homework_scores';

  insert into public.assignment_hw_snapshots
  select r.* from public.archive_restore_stage s
  join map_assignment ma on ma.old_id = (s.row_data ->> 'assignment_id')::uuid
  cross join lateral jsonb_populate_record(null::public.assignment_hw_snapshots,
    s.row_data || jsonb_build_object('id', gen_random_uuid(), 'class_id', v_class_id,
      'assignment_id', ma.new_id)) r
  where s.attempt_id = p_attempt_id and s.table_name = 'assignment_hw_snapshots';

  insert into public.free_passes
  select r.* from public.archive_restore_stage s
  cross join lateral jsonb_populate_record(null::public.free_passes,
    s.row_data || jsonb_build_object('id', gen_random_uuid(), 'class_id', v_class_id)) r
  where s.attempt_id = p_attempt_id and s.table_name = 'free_passes';

  perform set_config('clarity.restoring', 'on', true);

  insert into public.grades
  select r.* from public.archive_restore_stage s
  join map_lo ml on ml.old_id = (s.row_data ->> 'learning_objective_id')::uuid
  left join map_assignment ma on ma.old_id = nullif(btrim(s.row_data ->> 'assignment_id'), '')::uuid
  left join public.profiles lm on lm.id = nullif(btrim(s.row_data ->> 'last_modified_by'), '')::uuid
  cross join lateral jsonb_populate_record(null::public.grades,
    s.row_data || jsonb_build_object('id', gen_random_uuid(),
      'learning_objective_id', ml.new_id, 'assignment_id', ma.new_id, 'last_modified_by', lm.id)) r
  where s.attempt_id = p_attempt_id and s.table_name = 'grades';

  perform set_config('clarity.restoring', 'off', true);

  v_counts := jsonb_build_object(
    'classes', (select count(*) from public.classes where id = v_class_id),
    'learning_objectives', (select count(*) from public.learning_objectives where class_id = v_class_id),
    'assignments', (select count(*) from public.assignments where class_id = v_class_id),
    'assignment_objectives', (select count(*) from public.assignment_objectives ao
        join public.assignments a on a.id = ao.assignment_id where a.class_id = v_class_id),
    'enrollments', (select count(*) from public.enrollments where class_id = v_class_id),
    'grades', (select count(*) from public.grades g
        join public.learning_objectives lo on lo.id = g.learning_objective_id where lo.class_id = v_class_id),
    'homework_scores', (select count(*) from public.homework_scores where class_id = v_class_id),
    'assignment_hw_snapshots', (select count(*) from public.assignment_hw_snapshots where class_id = v_class_id),
    'free_passes', (select count(*) from public.free_passes where class_id = v_class_id));
  foreach v_table in array array['classes','learning_objectives','assignments','assignment_objectives',
      'enrollments','grades','homework_scores','assignment_hw_snapshots','free_passes'] loop
    if (v_counts ->> v_table)::bigint <> coalesce((p_expected ->> v_table)::bigint, 0) then
      raise exception 'The restored class did not match the archive. Nothing was restored.';
    end if;
  end loop;

  update public.archived_classes set restored_at = now(), restored_class_id = v_class_id
  where id = p_archive_id;
  delete from public.archive_restore_stage where attempt_id = p_attempt_id;
  return jsonb_build_object('class_id', v_class_id, 'counts', v_counts);
end;
$function$;

REVOKE ALL ON FUNCTION public.restore_archived_class(uuid, uuid, uuid, jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.restore_archived_class(uuid, uuid, uuid, jsonb) TO service_role;

COMMIT;
