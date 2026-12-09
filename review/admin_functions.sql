-- Admin review helpers for the hosted console (index.html).
--
-- The console talks to Neon over HTTPS with no long-lived session, so every
-- destructive review action must be a SINGLE statement. These functions put the
-- full safety logic (same chapter, verified and agreeing answers, child rows
-- preserved, audit snapshot) inside Postgres, which makes one click atomic.
--
-- They mirror dedupe/merge_questions.py and review/duplicate_reviews.py:
--   * abhyas_answer_key       -> dedupe/content_identity.answer_identity
--   * abhyas_merge_questions  -> dedupe/merge_questions.merge_question_rows
--   * abhyas_merge_exact_group-> review/dashboard.api_apply_exact_group
--   * abhyas_delete_question  -> review/dashboard.api_delete
--
-- Install or refresh them by running this whole file once. The console's
-- "Install / refresh helpers" button does exactly that.

CREATE TABLE IF NOT EXISTS dedup_deletions (
    id BIGSERIAL PRIMARY KEY,
    signature TEXT NOT NULL,
    canonical_id BIGINT NOT NULL,
    deleted_id BIGINT NOT NULL,
    question_text TEXT,
    options JSONB,
    correct_index INTEGER,
    correct_text TEXT,
    reason TEXT NOT NULL,
    snapshot JSONB,
    merged_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
ALTER TABLE dedup_deletions ADD COLUMN IF NOT EXISTS snapshot JSONB;
ALTER TABLE dedup_deletions ADD COLUMN IF NOT EXISTS merged_at TIMESTAMPTZ NOT NULL DEFAULT now();

CREATE TABLE IF NOT EXISTS dedupe_source_tombstones (
    id BIGSERIAL PRIMARY KEY,
    file_ref_id BIGINT NOT NULL,
    source_question_key TEXT NOT NULL,
    identity_key TEXT NOT NULL,
    deleted_question_id BIGINT NOT NULL,
    keeper_id BIGINT NOT NULL,
    reason TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (file_ref_id, source_question_key, identity_key)
);

CREATE TABLE IF NOT EXISTS review_deletions (
    id BIGSERIAL PRIMARY KEY,
    question_id BIGINT NOT NULL,
    snapshot JSONB NOT NULL,
    reason TEXT,
    deleted_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    restored_at TIMESTAMPTZ
);

-- Canonical answer identity. Must stay in step with
-- dedupe/content_identity.answer_identity: lowercase, drop punctuation and
-- whitespace, keep +-*/=<>^%~, and refuse inconsistent answer data.
-- One canonical answer string. A hyphen joining two letters is typography, so
-- "back-sight" equals "back sight"; a numeric hyphen is kept, because
-- "5-10%" is a range and must not collapse into "510%".
-- Only ASCII junk is removed: letters and digits outside ASCII (mr², σ, θ, µ)
-- are part of the answer and must survive, or "2/5mr²" would equal "2/5mr".
CREATE OR REPLACE FUNCTION abhyas_answer_norm(p_value text)
RETURNS text LANGUAGE sql IMMUTABLE AS $fn$
    SELECT regexp_replace(
               regexp_replace(
                   -- Unicode dashes become '-' and curly quotes/ellipsis vanish,
                   -- matching _PUNCT_MAP in dedupe/content_identity.py.
                   translate(lower(coalesce(p_value, '')),
                       U&'\2010\2011\2012\2013\2014\2015\2212\2018\2019\201A\201B\201C\201D\201E\2026\2032\2033\2035\2036',
                       '-------'),
                   '[\s!"#$&''(),.:;?@\[\\\]_{}|`]+', '', 'g'),
               -- Junk first, then the letter-hyphen rule: in LaTeX answers the
               -- neighbours only become letters once the braces are gone.
               '([a-z])-(?=[a-z])', '\1', 'g')
$fn$;

CREATE OR REPLACE FUNCTION abhyas_answer_key(
    p_correct_text text,
    p_correct_index integer,
    p_options jsonb
) RETURNS text
LANGUAGE sql IMMUTABLE AS $fn$
    SELECT CASE
        WHEN p_correct_index IS NOT NULL
             AND (p_options IS NULL
                  OR jsonb_typeof(p_options) <> 'array'
                  OR p_correct_index < 0
                  OR p_correct_index >= jsonb_array_length(p_options))
            THEN '__answer_conflict__'
        WHEN p_correct_index IS NOT NULL
             AND p_options IS NOT NULL
             AND jsonb_typeof(p_options) = 'array'
             AND nullif(btrim(coalesce(p_correct_text, '')), '') IS NOT NULL
             AND abhyas_answer_norm(p_correct_text)
                 <> abhyas_answer_norm(p_options ->> p_correct_index)
            THEN '__answer_conflict__'
        WHEN nullif(btrim(coalesce(p_correct_text, '')), '') IS NOT NULL
            THEN abhyas_answer_norm(p_correct_text)
        WHEN p_correct_index IS NOT NULL
             AND p_options IS NOT NULL
             AND jsonb_typeof(p_options) = 'array'
            THEN abhyas_answer_norm(p_options ->> p_correct_index)
        ELSE '__unanswered__'
    END
$fn$;

-- True when two canonical answers are the same answer, typos included.
-- Mirrors answers_equivalent() in dedupe/content_identity.py and
-- answersEquivalent() in review/identity.js:
--   * every digit and arithmetic sign must match exactly ("5-10%" is never
--     "10-15%", "2" is never "20");
--   * the letters must start and end the same ("increase" is never "decrease");
--   * fewer than five letters must match exactly;
--   * at most one wrong letter up to eight letters, two from nine letters.
CREATE OR REPLACE FUNCTION abhyas_answers_equivalent(p_a text, p_b text)
RETURNS boolean
LANGUAGE plpgsql IMMUTABLE AS $fn$
DECLARE
    v_figures_a text;
    v_figures_b text;
    v_letters_a text;
    v_letters_b text;
    v_span integer;
    v_allowed integer;
    v_previous integer[];
    v_current integer[];
    v_cost integer;
    i integer;
    j integer;
BEGIN
    IF p_a IS NULL OR p_b IS NULL OR p_a = '' OR p_b = '' THEN
        RETURN false;
    END IF;
    IF left(p_a, 2) = '__' OR left(p_b, 2) = '__' THEN
        RETURN false;
    END IF;
    IF p_a = p_b THEN
        RETURN true;
    END IF;

    v_figures_a := regexp_replace(p_a, '[a-z]', '', 'g');
    v_figures_b := regexp_replace(p_b, '[a-z]', '', 'g');
    IF v_figures_a <> v_figures_b THEN
        RETURN false;
    END IF;

    v_letters_a := regexp_replace(p_a, '[^a-z]', '', 'g');
    v_letters_b := regexp_replace(p_b, '[^a-z]', '', 'g');
    IF v_letters_a = v_letters_b THEN
        RETURN true;
    END IF;
    IF length(v_letters_a) < 5 OR length(v_letters_b) < 5 THEN
        RETURN false;
    END IF;
    IF left(v_letters_a, 1) <> left(v_letters_b, 1)
       OR right(v_letters_a, 1) <> right(v_letters_b, 1) THEN
        RETURN false;
    END IF;

    v_span := greatest(length(v_letters_a), length(v_letters_b));
    v_allowed := CASE WHEN v_span >= 9 THEN 2 ELSE 1 END;
    IF abs(length(v_letters_a) - length(v_letters_b)) > v_allowed THEN
        RETURN false;
    END IF;

    -- Banded Levenshtein; row i holds the distance for the first i letters.
    v_previous := ARRAY(SELECT generate_series(0, length(v_letters_a)));
    FOR j IN 1..length(v_letters_b) LOOP
        v_current := ARRAY[j];
        FOR i IN 1..length(v_letters_a) LOOP
            v_cost := CASE WHEN substr(v_letters_a, i, 1) = substr(v_letters_b, j, 1)
                           THEN 0 ELSE 1 END;
            v_current := v_current || LEAST(
                v_current[i] + 1,
                v_previous[i + 1] + 1,
                v_previous[i] + v_cost);
        END LOOP;
        v_previous := v_current;
    END LOOP;
    RETURN v_previous[length(v_letters_a) + 1] <= v_allowed;
END
$fn$;

-- Trimmed-down Levenshtein distance, used only by the merge gate below.
CREATE OR REPLACE FUNCTION abhyas_answer_distance(p_a text, p_b text)
RETURNS integer
LANGUAGE plpgsql IMMUTABLE AS $fn$
DECLARE
    v_previous integer[];
    v_current integer[];
    v_cost integer;
    i integer;
    j integer;
BEGIN
    IF p_a = p_b THEN
        RETURN 0;
    END IF;
    IF p_a IS NULL OR p_a = '' THEN
        RETURN coalesce(length(p_b), 0);
    END IF;
    IF p_b IS NULL OR p_b = '' THEN
        RETURN length(p_a);
    END IF;
    v_previous := ARRAY(SELECT generate_series(0, length(p_b)));
    FOR i IN 1..length(p_a) LOOP
        v_current := ARRAY[i];
        FOR j IN 1..length(p_b) LOOP
            v_cost := CASE WHEN substr(p_a, i, 1) = substr(p_b, j, 1) THEN 0 ELSE 1 END;
            v_current := v_current || LEAST(
                v_current[j] + 1,
                v_previous[j + 1] + 1,
                v_previous[j] + v_cost);
        END LOOP;
        v_previous := v_current;
    END LOOP;
    RETURN v_previous[length(p_b) + 1];
END
$fn$;

-- How alike two canonical answers are: 1 is identical, 0 is unrelated.
-- Mirrors answers_similarity() in dedupe/content_identity.py.
CREATE OR REPLACE FUNCTION abhyas_answer_similarity(p_a text, p_b text)
RETURNS numeric
LANGUAGE sql IMMUTABLE AS $fn$
    SELECT CASE
        WHEN p_a IS NULL OR p_b IS NULL OR p_a = '' OR p_b = ''
             OR left(p_a, 2) = '__' OR left(p_b, 2) = '__' THEN 0::numeric
        ELSE 1 - (abhyas_answer_distance(p_a, p_b)::numeric
                  / greatest(length(p_a), length(p_b)))
    END
$fn$;

-- True when a reviewer may merge two answers: a typo always, and anything at
-- least p_threshold alike (80% by default) when a person makes the call.
-- Bulk and pipeline merges keep using abhyas_answers_equivalent.
CREATE OR REPLACE FUNCTION abhyas_answers_mergeable(
    p_a text,
    p_b text,
    p_threshold numeric DEFAULT 0.80
) RETURNS boolean
LANGUAGE sql IMMUTABLE AS $fn$
    SELECT abhyas_answers_equivalent(p_a, p_b)
        OR (p_a IS NOT NULL AND p_b IS NOT NULL
            AND left(p_a, 1) = left(p_b, 1)
            AND right(p_a, 1) = right(p_b, 1)
            AND abhyas_answer_similarity(p_a, p_b) >= coalesce(p_threshold, 0.80))
$fn$;

-- Merge one duplicate into a keeper. Raises instead of merging when the two
-- rows are not in the same chapter or do not share one verified answer.
CREATE OR REPLACE FUNCTION abhyas_merge_questions(
    p_keeper bigint,
    p_duplicate bigint,
    p_reason text DEFAULT 'review',
    p_signature text DEFAULT 'manual'
) RETURNS jsonb
LANGUAGE plpgsql AS $fn$
DECLARE
    v_keeper_chapter bigint;
    v_duplicate_chapter bigint;
    v_keeper_answer text;
    v_duplicate_answer text;
    v_question jsonb;
    v_text text;
    v_options jsonb;
    v_index integer;
    v_correct_text text;
    v_snapshot jsonb;
    v_child record;
    v_child_rows jsonb;
    v_base integer;
    v_key text;
BEGIN
    IF p_keeper = p_duplicate THEN
        RAISE EXCEPTION 'keeper and duplicate must be different questions';
    END IF;

    PERFORM 1 FROM questions q WHERE q.id = p_keeper FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'keeper question % no longer exists', p_keeper;
    END IF;
    PERFORM 1 FROM questions q WHERE q.id = p_duplicate FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'duplicate question % no longer exists', p_duplicate;
    END IF;

    SELECT c.id INTO v_keeper_chapter
    FROM questions q
    JOIN files f ON f.id = q.file_ref_id
    JOIN books b ON b.id = f.book_id
    JOIN chapters c ON c.id = b.chapter_id
    WHERE q.id = p_keeper;

    SELECT c.id INTO v_duplicate_chapter
    FROM questions q
    JOIN files f ON f.id = q.file_ref_id
    JOIN books b ON b.id = f.book_id
    JOIN chapters c ON c.id = b.chapter_id
    WHERE q.id = p_duplicate;

    IF v_keeper_chapter IS NULL OR v_duplicate_chapter IS NULL THEN
        RAISE EXCEPTION 'both questions must belong to a chapter';
    END IF;
    IF v_keeper_chapter <> v_duplicate_chapter THEN
        RAISE EXCEPTION 'questions are not in the same chapter';
    END IF;

    SELECT abhyas_answer_key(q.correct_text, q.correct_index, q.options)
      INTO v_keeper_answer FROM questions q WHERE q.id = p_keeper;
    SELECT abhyas_answer_key(q.correct_text, q.correct_index, q.options)
      INTO v_duplicate_answer FROM questions q WHERE q.id = p_duplicate;

    IF left(v_keeper_answer, 2) = '__' THEN
        RAISE EXCEPTION 'keeper question has no valid, consistent answer';
    END IF;
    IF left(v_duplicate_answer, 2) = '__' THEN
        RAISE EXCEPTION 'duplicate question has no valid, consistent answer';
    END IF;
    -- A reviewer clicked this merge, so answers only need to be at least 80%
    -- alike. The similarity is written into the audit note by the caller and
    -- the console shows both answers before the button is enabled.
    IF NOT abhyas_answers_mergeable(v_keeper_answer, v_duplicate_answer) THEN
        RAISE EXCEPTION 'answers differ too much (% %% similar) to merge; fix one with Edit first',
            round(abhyas_answer_similarity(v_keeper_answer, v_duplicate_answer) * 100, 1);
    END IF;

    SELECT to_jsonb(q) INTO v_question FROM questions q WHERE q.id = p_duplicate;
    SELECT q.question_text, q.options, q.correct_index, q.correct_text
      INTO v_text, v_options, v_index, v_correct_text
      FROM questions q WHERE q.id = p_duplicate;

    v_snapshot := jsonb_build_object('question', v_question, 'child_rows', '{}'::jsonb);

    FOR v_child IN
        SELECT ns.nspname AS sch, rel.relname AS tbl, att.attname AS col
        FROM pg_constraint con
        JOIN pg_class rel ON rel.oid = con.conrelid
        JOIN pg_namespace ns ON ns.oid = rel.relnamespace
        JOIN pg_attribute att
          ON att.attrelid = con.conrelid AND att.attnum = con.conkey[1]
        WHERE con.contype = 'f'
          AND con.confrelid = 'questions'::regclass
          AND array_length(con.conkey, 1) = 1
        ORDER BY ns.nspname, rel.relname, att.attname
    LOOP
        v_key := v_child.sch || '.' || v_child.tbl || '.' || v_child.col;
        EXECUTE format(
            'SELECT coalesce(jsonb_agg(to_jsonb(child)), ''[]''::jsonb) FROM %I.%I child WHERE %I = $1',
            v_child.sch, v_child.tbl, v_child.col)
        INTO v_child_rows USING p_duplicate;
        v_snapshot := jsonb_set(v_snapshot, ARRAY['child_rows', v_key], v_child_rows);

        IF v_child.tbl = 'question_images' THEN
            SELECT coalesce(max(dst.position), -1) INTO v_base
              FROM question_images dst WHERE dst.question_id = p_keeper;
            INSERT INTO question_images (question_id, mime_type, data_base64, position)
            SELECT p_keeper, src.mime_type, src.data_base64,
                   v_base + row_number() OVER (ORDER BY src.position, src.id)
            FROM question_images src
            WHERE src.question_id = p_duplicate
              AND NOT EXISTS (
                  SELECT 1 FROM question_images dst
                  WHERE dst.question_id = p_keeper
                    AND dst.mime_type IS NOT DISTINCT FROM src.mime_type
                    AND dst.data_base64 IS NOT DISTINCT FROM src.data_base64);
            DELETE FROM question_images WHERE question_id = p_duplicate;
        ELSIF v_child.tbl = 'question_subtopics' THEN
            INSERT INTO question_subtopics
                (question_id, subtopic_id, confidence, matched_keywords, classified_by)
            SELECT p_keeper, src.subtopic_id, src.confidence, src.matched_keywords,
                   src.classified_by
            FROM question_subtopics src
            WHERE src.question_id = p_duplicate
              AND NOT EXISTS (
                  SELECT 1 FROM question_subtopics dst
                  WHERE dst.question_id = p_keeper
                    AND dst.subtopic_id = src.subtopic_id);
            DELETE FROM question_subtopics WHERE question_id = p_duplicate;
        ELSIF v_child.tbl = 'questions' AND v_child.col = 'canonical_id' THEN
            UPDATE questions SET canonical_id = NULL WHERE canonical_id = p_duplicate;
        ELSE
            EXECUTE format('UPDATE %I.%I SET %I = $1 WHERE %I = $2',
                           v_child.sch, v_child.tbl, v_child.col, v_child.col)
            USING p_keeper, p_duplicate;
        END IF;
    END LOOP;

    -- Remember the source row that was merged so a later Drive sync does not
    -- recreate it from the stale source JSON.
    IF (v_question ->> 'file_ref_id') IS NOT NULL
       AND coalesce(v_question ->> 'source_identity', v_question ->> 'identity_key', '') <> ''
    THEN
        INSERT INTO dedupe_source_tombstones
            (file_ref_id, source_question_key, identity_key,
             deleted_question_id, keeper_id, reason)
        VALUES (
            (v_question ->> 'file_ref_id')::bigint,
            coalesce(v_question ->> 'source_question_key', ''),
            coalesce(nullif(v_question ->> 'source_identity', ''), v_question ->> 'identity_key'),
            p_duplicate, p_keeper, p_reason)
        ON CONFLICT (file_ref_id, source_question_key, identity_key) DO UPDATE
            SET keeper_id = EXCLUDED.keeper_id,
                reason = EXCLUDED.reason,
                created_at = now();

        IF coalesce(v_question ->> 'identity_key', '') <> ''
           AND (v_question ->> 'identity_key') IS DISTINCT FROM (v_question ->> 'source_identity')
        THEN
            INSERT INTO dedupe_source_tombstones
                (file_ref_id, source_question_key, identity_key,
                 deleted_question_id, keeper_id, reason)
            VALUES (
                (v_question ->> 'file_ref_id')::bigint,
                coalesce(v_question ->> 'source_question_key', ''),
                v_question ->> 'identity_key',
                p_duplicate, p_keeper, p_reason)
            ON CONFLICT (file_ref_id, source_question_key, identity_key) DO UPDATE
                SET keeper_id = EXCLUDED.keeper_id,
                    reason = EXCLUDED.reason,
                    created_at = now();
        END IF;
    END IF;

    INSERT INTO dedup_deletions
        (signature, canonical_id, deleted_id, question_text, options,
         correct_index, correct_text, reason, snapshot)
    VALUES (coalesce(p_signature, 'manual'), p_keeper, p_duplicate, v_text, v_options,
            v_index, v_correct_text, coalesce(p_reason, 'manual'), v_snapshot);

    IF to_regclass('dedupe_review_candidates') IS NOT NULL THEN
        UPDATE dedupe_review_candidates
           SET status = 'rejected', review_note = 'question merged', reviewed_at = now()
         WHERE status = 'pending' AND (q1_id = p_duplicate OR q2_id = p_duplicate);
    END IF;

    IF to_regclass('reported_questions') IS NOT NULL THEN
        UPDATE reported_questions
           SET qid = p_keeper
         WHERE qid = p_duplicate;
    END IF;

    DELETE FROM questions WHERE id = p_duplicate;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'question % was not deleted', p_duplicate;
    END IF;

    RETURN jsonb_build_object('ok', true, 'keeper_id', p_keeper,
                              'deleted_id', p_duplicate, 'reason', p_reason);
END
$fn$;

-- Merge every answer-agreeing copy in one chapter-scoped exact group.
-- Conflicting or unanswered copies are left alone for a human decision.
CREATE OR REPLACE FUNCTION abhyas_merge_exact_group(
    p_chapter_id bigint,
    p_identity_key text,
    p_reason text DEFAULT 'review_exact_group'
) RETURNS jsonb
LANGUAGE plpgsql AS $fn$
DECLARE
    v_group_key record;
    v_keeper bigint;
    v_ids bigint[];
    v_id bigint;
    v_total integer;
    v_merged integer := 0;
BEGIN
    IF p_identity_key IS NULL OR p_identity_key = '' THEN
        RAISE EXCEPTION 'identity key is required';
    END IF;

    SELECT count(*)::int INTO v_total
    FROM questions q
    JOIN files f ON f.id = q.file_ref_id
    JOIN books b ON b.id = f.book_id
    JOIN chapters c ON c.id = b.chapter_id
    WHERE c.id = p_chapter_id
      AND q.identity_key = p_identity_key
      AND q.canonical_id IS NULL;

    IF v_total < 2 THEN
        RAISE EXCEPTION 'this exact duplicate group no longer has multiple live questions';
    END IF;

    FOR v_group_key IN
        SELECT abhyas_answer_key(q.correct_text, q.correct_index, q.options) AS answer_key
        FROM questions q
        JOIN files f ON f.id = q.file_ref_id
        JOIN books b ON b.id = f.book_id
        JOIN chapters c ON c.id = b.chapter_id
        WHERE c.id = p_chapter_id
          AND q.identity_key = p_identity_key
          AND q.canonical_id IS NULL
        GROUP BY 1
        HAVING count(*) > 1
    LOOP
        CONTINUE WHEN left(v_group_key.answer_key, 2) = '__';

        SELECT q.id INTO v_keeper
        FROM questions q
        JOIN files f ON f.id = q.file_ref_id
        JOIN books b ON b.id = f.book_id
        JOIN chapters c ON c.id = b.chapter_id
        WHERE c.id = p_chapter_id
          AND q.identity_key = p_identity_key
          AND q.canonical_id IS NULL
          AND abhyas_answer_key(q.correct_text, q.correct_index, q.options)
              = v_group_key.answer_key
        ORDER BY (q.corrected_at IS NULL), q.corrected_at DESC NULLS LAST,
                 q.quality_score DESC NULLS LAST, q.id
        LIMIT 1;

        SELECT array_agg(q.id ORDER BY q.id) INTO v_ids
        FROM questions q
        JOIN files f ON f.id = q.file_ref_id
        JOIN books b ON b.id = f.book_id
        JOIN chapters c ON c.id = b.chapter_id
        WHERE c.id = p_chapter_id
          AND q.identity_key = p_identity_key
          AND q.canonical_id IS NULL
          AND q.id <> v_keeper
          AND abhyas_answer_key(q.correct_text, q.correct_index, q.options)
              = v_group_key.answer_key;

        FOREACH v_id IN ARRAY coalesce(v_ids, '{}'::bigint[]) LOOP
            PERFORM abhyas_merge_questions(v_keeper, v_id, p_reason, p_identity_key);
            v_merged := v_merged + 1;
        END LOOP;
    END LOOP;

    RETURN jsonb_build_object('ok', true, 'merged', v_merged,
                              'retained', v_total - v_merged,
                              'reason', 'only copies with an exact identity and a matching verified answer merge');
END
$fn$;

-- Merge every pending near-duplicate pair whose two copies already resolve to
-- one identical verified answer, in a single guarded pass.
--
-- Gives the reviewer the same power as clicking "Merge" a thousand times, but
-- without letting a wrong pair through: the two answer keys are compared inside
-- Postgres and a pair is skipped unless they are equal and real. Unanswered or
-- conflicting pairs are left pending with a note explaining the refusal, so a
-- human still decides those. Keeping copy wins by corrected flag, then quality
-- score, then the older id, matching abhyas_merge_exact_group.
--
-- p_limit caps how many pairs one call touches; the console calls this in chunks
-- so a large queue can never exceed the HTTP statement timeout.
-- p_dry_run=true reports what would merge without changing anything.
CREATE OR REPLACE FUNCTION abhyas_merge_agreeing_candidates(
    p_limit integer DEFAULT 500,
    p_dry_run boolean DEFAULT false
) RETURNS jsonb
LANGUAGE plpgsql AS $fn$
DECLARE
    v_ids bigint[];
    v_candidate_id bigint;
    v_pair record;
    v_keeper bigint;
    v_duplicate bigint;
    v_matched integer := 0;
    v_merged integer := 0;
    v_failed integer := 0;
    v_remaining integer := 0;
BEGIN
    -- Snapshot the candidate ids first: merging deletes question rows and
    -- rewrites other candidates, which must not disturb an open cursor.
    SELECT coalesce(array_agg(s.id ORDER BY s.id), '{}'::bigint[]) INTO v_ids
    FROM (
        SELECT d.id
        FROM dedupe_review_candidates d
        JOIN questions q1 ON q1.id = d.q1_id
        JOIN questions q2 ON q2.id = d.q2_id
        WHERE d.status = 'pending'
          AND abhyas_answers_equivalent(
                  abhyas_answer_key(q1.correct_text, q1.correct_index, q1.options),
                  abhyas_answer_key(q2.correct_text, q2.correct_index, q2.options))
        ORDER BY d.id
        LIMIT greatest(coalesce(p_limit, 500), 0)
    ) s;
    v_matched := coalesce(array_length(v_ids, 1), 0);

    FOREACH v_candidate_id IN ARRAY v_ids LOOP
        SELECT d.q1_id, d.q2_id,
               q1.corrected_at AS q1_corrected,
               coalesce(q1.quality_score, 0) AS q1_quality,
               q2.corrected_at AS q2_corrected,
               coalesce(q2.quality_score, 0) AS q2_quality
          INTO v_pair
          FROM dedupe_review_candidates d
          JOIN questions q1 ON q1.id = d.q1_id
          JOIN questions q2 ON q2.id = d.q2_id
         WHERE d.id = v_candidate_id
           AND d.status = 'pending'
           AND abhyas_answers_equivalent(
                   abhyas_answer_key(q1.correct_text, q1.correct_index, q1.options),
                   abhyas_answer_key(q2.correct_text, q2.correct_index, q2.options));
        CONTINUE WHEN NOT FOUND;

        IF v_pair.q1_corrected IS NOT NULL AND v_pair.q2_corrected IS NULL THEN
            v_keeper := v_pair.q1_id;
            v_duplicate := v_pair.q2_id;
        ELSIF v_pair.q2_corrected IS NOT NULL AND v_pair.q1_corrected IS NULL THEN
            v_keeper := v_pair.q2_id;
            v_duplicate := v_pair.q1_id;
        ELSIF v_pair.q1_quality > v_pair.q2_quality THEN
            v_keeper := v_pair.q1_id;
            v_duplicate := v_pair.q2_id;
        ELSIF v_pair.q2_quality > v_pair.q1_quality THEN
            v_keeper := v_pair.q2_id;
            v_duplicate := v_pair.q1_id;
        ELSIF v_pair.q1_id <= v_pair.q2_id THEN
            v_keeper := v_pair.q1_id;
            v_duplicate := v_pair.q2_id;
        ELSE
            v_keeper := v_pair.q2_id;
            v_duplicate := v_pair.q1_id;
        END IF;

        CONTINUE WHEN p_dry_run;

        BEGIN
            PERFORM abhyas_merge_questions(v_keeper, v_duplicate, 'bulk_agreeing', 'bulk');
            UPDATE dedupe_review_candidates
               SET status = 'merged', reviewed_at = now(),
                   review_note = 'bulk merged into #' || v_keeper
             WHERE id = v_candidate_id;
            v_merged := v_merged + 1;
        EXCEPTION WHEN others THEN
            v_failed := v_failed + 1;
            UPDATE dedupe_review_candidates
               SET review_note = 'bulk merge refused: ' || SQLERRM
             WHERE id = v_candidate_id;
        END;
    END LOOP;

    SELECT count(*)::int INTO v_remaining
    FROM dedupe_review_candidates d
    JOIN questions q1 ON q1.id = d.q1_id
    JOIN questions q2 ON q2.id = d.q2_id
    WHERE d.status = 'pending'
      AND abhyas_answers_equivalent(
              abhyas_answer_key(q1.correct_text, q1.correct_index, q1.options),
              abhyas_answer_key(q2.correct_text, q2.correct_index, q2.options));

    RETURN jsonb_build_object(
        'ok', true,
        'dry_run', coalesce(p_dry_run, false),
        'matched', v_matched,
        'merged', v_merged,
        'failed', v_failed,
        'remaining', v_remaining,
        'reason', 'only pairs that already share one identical verified answer merge'
    );
END
$fn$;

-- Delete one question with an audit snapshot, its child rows, and any pending
-- review pair that pointed at it.
CREATE OR REPLACE FUNCTION abhyas_delete_question(
    p_id bigint,
    p_reason text DEFAULT 'console delete'
) RETURNS jsonb
LANGUAGE plpgsql AS $fn$
DECLARE
    v_question jsonb;
    v_snapshot jsonb;
    v_child record;
    v_child_rows jsonb;
    v_key text;
    v_audit_id bigint;
BEGIN
    PERFORM 1 FROM questions q WHERE q.id = p_id FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'question % no longer exists', p_id;
    END IF;

    SELECT to_jsonb(q) INTO v_question FROM questions q WHERE q.id = p_id;
    v_snapshot := jsonb_build_object('question', v_question, 'child_rows', '{}'::jsonb);

    FOR v_child IN
        SELECT ns.nspname AS sch, rel.relname AS tbl, att.attname AS col
        FROM pg_constraint con
        JOIN pg_class rel ON rel.oid = con.conrelid
        JOIN pg_namespace ns ON ns.oid = rel.relnamespace
        JOIN pg_attribute att
          ON att.attrelid = con.conrelid AND att.attnum = con.conkey[1]
        WHERE con.contype = 'f'
          AND con.confrelid = 'questions'::regclass
          AND array_length(con.conkey, 1) = 1
        ORDER BY ns.nspname, rel.relname, att.attname
    LOOP
        v_key := v_child.sch || '.' || v_child.tbl || '.' || v_child.col;
        EXECUTE format(
            'SELECT coalesce(jsonb_agg(to_jsonb(child)), ''[]''::jsonb) FROM %I.%I child WHERE %I = $1',
            v_child.sch, v_child.tbl, v_child.col)
        INTO v_child_rows USING p_id;
        v_snapshot := jsonb_set(v_snapshot, ARRAY['child_rows', v_key], v_child_rows);
    END LOOP;

    INSERT INTO review_deletions (question_id, snapshot, reason)
    VALUES (p_id, v_snapshot, coalesce(p_reason, 'console delete'))
    RETURNING id INTO v_audit_id;

    IF to_regclass('dedupe_review_candidates') IS NOT NULL THEN
        DELETE FROM dedupe_review_candidates WHERE q1_id = p_id OR q2_id = p_id;
    END IF;

    FOR v_child IN
        SELECT ns.nspname AS sch, rel.relname AS tbl, att.attname AS col
        FROM pg_constraint con
        JOIN pg_class rel ON rel.oid = con.conrelid
        JOIN pg_namespace ns ON ns.oid = rel.relnamespace
        JOIN pg_attribute att
          ON att.attrelid = con.conrelid AND att.attnum = con.conkey[1]
        WHERE con.contype = 'f'
          AND con.confrelid = 'questions'::regclass
          AND array_length(con.conkey, 1) = 1
        ORDER BY ns.nspname, rel.relname, att.attname
    LOOP
        IF v_child.tbl = 'questions' AND v_child.col = 'canonical_id' THEN
            EXECUTE format('UPDATE %I.%I SET %I = NULL WHERE %I = $1',
                           v_child.sch, v_child.tbl, v_child.col, v_child.col)
            USING p_id;
        ELSE
            EXECUTE format('DELETE FROM %I.%I WHERE %I = $1',
                           v_child.sch, v_child.tbl, v_child.col)
            USING p_id;
        END IF;
    END LOOP;

    DELETE FROM questions WHERE id = p_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'question % was not deleted', p_id;
    END IF;

    RETURN jsonb_build_object('ok', true, 'id', p_id, 'audit_id', v_audit_id);
END
$fn$;

-- ---------------------------------------------------------------------------
-- Direct correction by question id (numeric questions.id OR public qn id).
--
-- One call = one transaction: update the question, remember the correction so
-- the next Drive sync cannot restore the old text, log it in
-- applied_corrections, and keep a before/after snapshot in admin_corrections.
-- The identity hash / quality score are computed by the caller with
-- review/identity.js (parity-tested against dedupe/content_identity.py).
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS admin_corrections (
    id               bigserial PRIMARY KEY,
    question_id      bigint      NOT NULL,
    stable_qn_id     text,
    before_snapshot  jsonb       NOT NULL,
    after_snapshot   jsonb       NOT NULL,
    note             text,
    actor            text,
    source_recorded  boolean     NOT NULL DEFAULT false,
    created_at       timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE admin_corrections
    ADD COLUMN IF NOT EXISTS before_identity_key text,
    ADD COLUMN IF NOT EXISTS before_quality      real,
    ADD COLUMN IF NOT EXISTS before_corrected_at timestamptz,
    ADD COLUMN IF NOT EXISTS alias_id            bigint,
    ADD COLUMN IF NOT EXISTS replaced_aliases    jsonb NOT NULL DEFAULT '[]'::jsonb,
    ADD COLUMN IF NOT EXISTS reverted_at         timestamptz,
    ADD COLUMN IF NOT EXISTS reverted_by         text;
CREATE INDEX IF NOT EXISTS idx_admin_corrections_question
    ON admin_corrections (question_id, created_at DESC);

CREATE TABLE IF NOT EXISTS applied_corrections (
    uid TEXT NOT NULL, corrected_at TIMESTAMPTZ NOT NULL,
    applied_at TIMESTAMPTZ NOT NULL DEFAULT now(), matched_by TEXT,
    question_id BIGINT, file_id TEXT, before_identity TEXT,
    after_identity TEXT, notes TEXT, PRIMARY KEY (uid, corrected_at)
);

CREATE TABLE IF NOT EXISTS correction_source_aliases_v2 (
    alias_id BIGSERIAL PRIMARY KEY, chapter_id INTEGER NOT NULL,
    source_identity TEXT NOT NULL, source_location TEXT NOT NULL,
    source_number TEXT NOT NULL DEFAULT '', question_text TEXT NOT NULL,
    options JSONB NOT NULL, correct_index INTEGER, correct_text TEXT,
    explanation TEXT, identity_key TEXT NOT NULL,
    quality_score REAL NOT NULL DEFAULT 0,
    corrected_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS reported_questions (
    id              TEXT PRIMARY KEY,
    uid             TEXT,
    qid             BIGINT,
    file_id         TEXT,
    question_snapshot TEXT,
    options_snapshot  TEXT,
    correct_index   INTEGER,
    chosen_index    INTEGER,
    reason          TEXT,
    note            TEXT,
    reported_by     TEXT,
    reported_at     TIMESTAMPTZ,
    status          TEXT,
    resolved_at     TIMESTAMPTZ,
    resolved_by     TEXT,
    corrected       BOOLEAN DEFAULT FALSE,
    corrected_snapshot TEXT,
    section         TEXT,
    app_version     TEXT,
    migrated_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- backend_dirty = a change made here that the Apps Script backend has not
-- received yet (pushed by sync/sync_reports.py). correction_audit_id links a
-- report to the admin correction that closed it, so an undo can reopen it.
ALTER TABLE reported_questions
    ADD COLUMN IF NOT EXISTS backend_dirty       boolean NOT NULL DEFAULT false,
    ADD COLUMN IF NOT EXISTS backend_synced_at   timestamptz,
    ADD COLUMN IF NOT EXISTS correction_audit_id bigint;
CREATE INDEX IF NOT EXISTS idx_reported_questions_qid ON reported_questions (qid);
CREATE INDEX IF NOT EXISTS idx_reported_questions_dirty
    ON reported_questions (id) WHERE backend_dirty;

-- Close every open report about a question (and about questions merged into
-- it) that was corrected after the report was filed. Called by the pipeline
-- for all corrections, and by abhyas_apply_correction for the one just made.
CREATE OR REPLACE FUNCTION abhyas_reconcile_reports(
    p_qids     bigint[] DEFAULT NULL,
    p_actor    text     DEFAULT 'reconcile',
    p_audit_id bigint   DEFAULT NULL
) RETURNS text[]
LANGUAGE plpgsql AS $fn$
DECLARE
    v_ids text[];
BEGIN
    WITH RECURSIVE links AS (
        SELECT c.canonical_id AS parent_id, c.id AS child_id
          FROM questions c
         WHERE c.canonical_id IS NOT NULL
        UNION
        SELECT d.canonical_id AS parent_id, d.deleted_id AS child_id
          FROM dedup_deletions d
    ), fam(root, id, depth) AS (
        SELECT q.id, q.id, 0
          FROM questions q
         WHERE q.canonical_id IS NULL
           AND (p_qids IS NULL OR q.id = ANY (p_qids))
        UNION ALL
        SELECT f.root, l.child_id, f.depth + 1
          FROM links l
          JOIN fam f ON l.parent_id = f.id
         WHERE f.depth < 10
           AND l.child_id <> l.parent_id
    ), hit AS (
        SELECT DISTINCT ON (rq.id) rq.id AS report_id, f.root
          FROM reported_questions rq
          JOIN fam f ON f.id = rq.qid
          JOIN questions q ON q.id = f.root
         WHERE rq.status IS DISTINCT FROM 'resolved'
           AND q.corrected_at IS NOT NULL
           AND (rq.reported_at IS NULL OR q.corrected_at >= rq.reported_at)
         ORDER BY rq.id, f.depth ASC
    ), upd AS (
        UPDATE reported_questions rq
           SET status = 'resolved', resolved_at = now(), resolved_by = p_actor,
               corrected = true, backend_dirty = true,
               -- a re-close by the pipeline (stale backend answered 'open')
               -- must not sever the link to the correction that first closed it
               correction_audit_id = coalesce(p_audit_id, rq.correction_audit_id),
               corrected_snapshot = (
                   SELECT jsonb_build_object('question', q.question_text,
                          'options', q.options, 'correctIndex', q.correct_index,
                          'explanation', q.explanation)::text
                     FROM questions q WHERE q.id = hit.root)
          FROM hit WHERE rq.id = hit.report_id
        RETURNING rq.id
    )
    SELECT coalesce(array_agg(id), '{}') INTO v_ids FROM upd;
    RETURN v_ids;
END
$fn$;

-- Resolve a reference to the LIVE question row: numeric id, or public qn id
-- (case-insensitive), following canonical_id or dedup_deletions hops left by merges.
CREATE OR REPLACE FUNCTION abhyas_resolve_question(p_ref text)
RETURNS TABLE (question_id bigint, requested_id bigint, hops int)
LANGUAGE plpgsql STABLE AS $fn$
DECLARE
    v_ref text := btrim(coalesce(p_ref, ''));
    v_start bigint;
    v_cur bigint;
    v_canon bigint;
    v_hops int := 0;
BEGIN
    IF v_ref = '' THEN RETURN; END IF;
    IF v_ref ~ '^[0-9]{1,18}$' THEN
        v_start := v_ref::bigint;
    ELSE
        SELECT q.id INTO v_start FROM questions q
         WHERE lower(q.stable_qn_id) = lower(v_ref) LIMIT 1;
    END IF;
    IF v_start IS NULL THEN RETURN; END IF;
    v_cur := v_start;
    LOOP
        SELECT q.canonical_id INTO v_canon FROM questions q WHERE q.id = v_cur;
        IF NOT FOUND THEN
            SELECT d.canonical_id INTO v_canon
              FROM dedup_deletions d
             WHERE d.deleted_id = v_cur
             ORDER BY d.id DESC
             LIMIT 1;
            IF NOT FOUND OR v_canon IS NULL THEN RETURN; END IF;
            v_cur := v_canon;
            v_hops := v_hops + 1;
            IF v_hops > 10 THEN RETURN; END IF;
            CONTINUE;
        END IF;
        EXIT WHEN v_canon IS NULL;
        v_cur := v_canon;
        v_hops := v_hops + 1;
        IF v_hops > 10 THEN RETURN; END IF;
    END LOOP;
    question_id := v_cur; requested_id := v_start; hops := v_hops;
    RETURN NEXT;
END
$fn$;

CREATE OR REPLACE FUNCTION abhyas_apply_correction(
    p_ref             text,
    p_question        text,
    p_options         jsonb,
    p_correct_index   integer,
    p_explanation     text,
    p_identity_key    text,
    p_source_identity text,
    p_quality         real,
    p_source_location text    DEFAULT NULL,
    p_source_number   text    DEFAULT '',
    p_note            text    DEFAULT NULL,
    p_actor           text    DEFAULT 'console',
    p_record_source   boolean DEFAULT true
) RETURNS jsonb
LANGUAGE plpgsql AS $fn$
DECLARE
    v_id bigint;
    v_requested bigint;
    v_hops int;
    v_old questions%ROWTYPE;
    v_chapter_id integer;
    v_file_id text;
    v_correct_text text;
    v_recorded boolean := false;
    v_now timestamptz := now();
    v_opt jsonb;
    v_alias_id bigint;
    v_replaced jsonb := '[]'::jsonb;
    v_audit bigint;
    v_reports text[];
BEGIN
    SELECT r.question_id, r.requested_id, r.hops
      INTO v_id, v_requested, v_hops
      FROM abhyas_resolve_question(p_ref) r;
    IF v_id IS NULL THEN
        RAISE EXCEPTION 'question reference % not found', p_ref;
    END IF;

    SELECT * INTO v_old FROM questions WHERE id = v_id FOR UPDATE;

    IF btrim(coalesce(p_question, '')) = '' THEN
        RAISE EXCEPTION 'question text cannot be empty';
    END IF;
    IF p_options IS NULL OR jsonb_typeof(p_options) <> 'array'
       OR jsonb_array_length(p_options) < 2 THEN
        RAISE EXCEPTION 'options must be an array of at least 2 entries';
    END IF;
    FOR v_opt IN SELECT value FROM jsonb_array_elements(p_options) LOOP
        IF jsonb_typeof(v_opt) <> 'string' OR btrim(v_opt #>> '{}') = '' THEN
            RAISE EXCEPTION 'every option must be non-empty text';
        END IF;
    END LOOP;
    IF p_correct_index IS NULL THEN
        -- never invent or blank an answer: only allowed if it was already unanswered
        IF v_old.correct_index IS NOT NULL THEN
            RAISE EXCEPTION 'correct_index is required (question already has an answer)';
        END IF;
    ELSIF p_correct_index < 0 OR p_correct_index >= jsonb_array_length(p_options) THEN
        RAISE EXCEPTION 'correct_index % is outside the % options',
            p_correct_index, jsonb_array_length(p_options);
    END IF;
    IF coalesce(p_identity_key, '') = '' OR coalesce(p_source_identity, '') = '' THEN
        RAISE EXCEPTION 'identity keys are required (compute them with identity.js)';
    END IF;

    v_correct_text := CASE WHEN p_correct_index IS NULL THEN NULL
                           ELSE p_options ->> p_correct_index END;

    SELECT c.id, f.file_id INTO v_chapter_id, v_file_id
      FROM files f JOIN books b ON b.id = f.book_id
      JOIN chapters c ON c.id = b.chapter_id
     WHERE f.id = v_old.file_ref_id;

    UPDATE questions
       SET question_text   = btrim(p_question),
           options         = p_options,
           correct_index   = p_correct_index,
           correct_text    = v_correct_text,
           explanation     = coalesce(p_explanation, ''),
           identity_key    = p_identity_key,
           source_identity = coalesce(source_identity, p_source_identity),
           identity_version = 2,
           quality_score   = coalesce(p_quality, 0),
           corrected_at    = v_now
     WHERE id = v_id;

    IF p_record_source AND v_chapter_id IS NOT NULL
       AND coalesce(p_source_location, '') <> '' THEN
        -- newer alias supersedes older ones for the same source question;
        -- the old rows are kept in the audit row so an undo can restore them
        SELECT coalesce(jsonb_agg(to_jsonb(a)), '[]'::jsonb) INTO v_replaced
          FROM correction_source_aliases_v2 a
         WHERE a.chapter_id = v_chapter_id
           AND a.source_identity = coalesce(v_old.source_identity, p_source_identity)
           AND a.source_location = p_source_location
           AND a.source_number = coalesce(p_source_number, '');
        DELETE FROM correction_source_aliases_v2
         WHERE chapter_id = v_chapter_id
           AND source_identity = coalesce(v_old.source_identity, p_source_identity)
           AND source_location = p_source_location
           AND source_number = coalesce(p_source_number, '');
        INSERT INTO correction_source_aliases_v2
            (chapter_id, source_identity, source_location, source_number,
             question_text, options, correct_index, correct_text, explanation,
             identity_key, quality_score, corrected_at)
        VALUES (v_chapter_id, coalesce(v_old.source_identity, p_source_identity),
                p_source_location, coalesce(p_source_number, ''),
                btrim(p_question), p_options, p_correct_index, v_correct_text,
                coalesce(p_explanation, ''), p_identity_key,
                coalesce(p_quality, 0), v_now)
        RETURNING alias_id INTO v_alias_id;
        v_recorded := true;
    END IF;

    INSERT INTO applied_corrections
        (uid, corrected_at, matched_by, question_id, file_id, notes,
         before_identity, after_identity)
    VALUES ('admin:' || v_id::text, v_now, 'admin_console', v_id, v_file_id,
            coalesce(p_note, ''), v_old.identity_key, p_identity_key);

    INSERT INTO admin_corrections
        (question_id, stable_qn_id, before_snapshot, after_snapshot, note,
         actor, source_recorded, before_identity_key, before_quality,
         before_corrected_at, alias_id, replaced_aliases)
    VALUES (v_id, v_old.stable_qn_id,
            jsonb_build_object('question_text', v_old.question_text,
                'options', v_old.options, 'correct_index', v_old.correct_index,
                'explanation', v_old.explanation),
            jsonb_build_object('question_text', btrim(p_question),
                'options', p_options, 'correct_index', p_correct_index,
                'explanation', coalesce(p_explanation, '')),
            p_note, coalesce(p_actor, 'console'), v_recorded,
            v_old.identity_key, v_old.quality_score, v_old.corrected_at,
            v_alias_id, v_replaced)
    RETURNING id INTO v_audit;

    v_reports := abhyas_reconcile_reports(ARRAY[v_id], coalesce(p_actor, 'console'), v_audit);

    RETURN jsonb_build_object('ok', true, 'id', v_id,
        'audit_id', v_audit, 'reports_resolved', to_jsonb(v_reports),
        'requested_id', v_requested, 'canonical_hops', v_hops,
        'stable_qn_id', v_old.stable_qn_id, 'source_recorded', v_recorded);
END
$fn$;

-- Transfer deferred classifications to a real subtopic.
-- Moves every question_subtopics row that was left as 'deferred' (LLM outage
-- leftovers) and whose current subtopic belongs to the same chapter as the
-- target subtopic, reassigning it to the target subtopic and marking it
-- 'manual'. Rows in other chapters are untouched, so a transfer can never
-- leak a question into the wrong chapter. Returns the number moved.
CREATE OR REPLACE FUNCTION abhyas_transfer_deferred(
    p_target_subtopic bigint,
    p_actor           text DEFAULT 'console'
) RETURNS jsonb
LANGUAGE plpgsql AS $fn$
DECLARE
    v_chapter_id bigint;
    v_code       text;
    v_moved      integer := 0;
    v_deduped    integer := 0;
BEGIN
    SELECT s.chapter_id, s.code INTO v_chapter_id, v_code
      FROM subtopics s WHERE s.id = p_target_subtopic;
    IF v_chapter_id IS NULL THEN
        RAISE EXCEPTION 'target subtopic % does not exist', p_target_subtopic;
    END IF;
    IF v_code = 'mixedqn' THEN
        RAISE EXCEPTION 'target subtopic % cannot be mixedqn', p_target_subtopic;
    END IF;

    WITH deduped AS (
        DELETE FROM question_subtopics qs
         WHERE qs.classified_by = 'deferred'
           AND EXISTS (SELECT 1 FROM questions q
                        WHERE q.id = qs.question_id
                          AND q.canonical_id IS NULL)
           AND EXISTS (SELECT 1 FROM subtopics s
                        WHERE s.id = qs.subtopic_id
                          AND s.chapter_id = v_chapter_id)
           AND EXISTS (SELECT 1 FROM question_subtopics dup
                        WHERE dup.question_id = qs.question_id
                          AND dup.subtopic_id = p_target_subtopic)
        RETURNING qs.question_id
    )
    SELECT count(*)::int INTO v_deduped FROM deduped;

    WITH moved AS (
        UPDATE question_subtopics qs
           SET subtopic_id = p_target_subtopic,
               classified_by = 'manual',
               confidence = NULL,
               matched_keywords = NULL
         WHERE qs.classified_by = 'deferred'
           AND EXISTS (SELECT 1 FROM questions q
                        WHERE q.id = qs.question_id
                          AND q.canonical_id IS NULL)
           AND EXISTS (SELECT 1 FROM subtopics s
                        WHERE s.id = qs.subtopic_id
                          AND s.chapter_id = v_chapter_id)
        RETURNING qs.question_id
    )
    SELECT count(*)::int INTO v_moved FROM moved;

    RETURN jsonb_build_object('ok', true, 'moved', v_moved + v_deduped,
        'target_subtopic', p_target_subtopic, 'chapter_id', v_chapter_id,
        'actor', coalesce(p_actor, 'console'));
END
$fn$;

-- Undo one admin correction. Only the NEWEST un-reverted correction of a
-- question can be undone, and only while the question still holds exactly
-- what that correction wrote (a later merge/edit blocks it instead of being
-- silently overwritten).
CREATE OR REPLACE FUNCTION abhyas_revert_correction(
    p_audit_id bigint,
    p_actor    text DEFAULT 'console'
) RETURNS jsonb
LANGUAGE plpgsql AS $fn$
DECLARE
    v_a admin_corrections%ROWTYPE;
    v_q questions%ROWTYPE;
    v_before jsonb;
    v_after jsonb;
BEGIN
    SELECT * INTO v_a FROM admin_corrections WHERE id = p_audit_id FOR UPDATE;
    IF NOT FOUND THEN RAISE EXCEPTION 'correction % not found', p_audit_id; END IF;
    IF v_a.reverted_at IS NOT NULL THEN
        RAISE EXCEPTION 'correction % was already undone', p_audit_id;
    END IF;
    IF EXISTS (SELECT 1 FROM admin_corrections n
                WHERE n.question_id = v_a.question_id AND n.id > v_a.id
                  AND n.reverted_at IS NULL) THEN
        RAISE EXCEPTION 'a newer correction exists for this question - undo that one first';
    END IF;

    SELECT * INTO v_q FROM questions WHERE id = v_a.question_id FOR UPDATE;
    IF NOT FOUND THEN RAISE EXCEPTION 'question % no longer exists', v_a.question_id; END IF;

    v_before := v_a.before_snapshot;
    v_after  := v_a.after_snapshot;
    IF v_q.question_text IS DISTINCT FROM (v_after ->> 'question_text')
       OR v_q.options IS DISTINCT FROM (v_after -> 'options')
       OR v_q.correct_index IS DISTINCT FROM NULLIF(v_after ->> 'correct_index', '')::int THEN
        RAISE EXCEPTION 'question % changed since this correction - not undoing', v_a.question_id;
    END IF;

    UPDATE questions SET
        question_text = v_before ->> 'question_text',
        options       = v_before -> 'options',
        correct_index = NULLIF(v_before ->> 'correct_index', '')::int,
        correct_text  = CASE WHEN NULLIF(v_before ->> 'correct_index', '') IS NULL THEN NULL
                             ELSE (v_before -> 'options') ->> (v_before ->> 'correct_index')::int END,
        explanation   = v_before ->> 'explanation',
        identity_key  = coalesce(v_a.before_identity_key, identity_key),
        quality_score = coalesce(v_a.before_quality, quality_score),
        corrected_at  = v_a.before_corrected_at
     WHERE id = v_a.question_id;

    IF v_a.alias_id IS NOT NULL THEN
        DELETE FROM correction_source_aliases_v2 WHERE alias_id = v_a.alias_id;
    END IF;
    IF jsonb_typeof(v_a.replaced_aliases) = 'array'
       AND jsonb_array_length(v_a.replaced_aliases) > 0 THEN
        INSERT INTO correction_source_aliases_v2
        SELECT * FROM jsonb_populate_recordset(
            null::correction_source_aliases_v2, v_a.replaced_aliases)
        ON CONFLICT DO NOTHING;
    END IF;

    UPDATE reported_questions
       SET status = 'open', resolved_at = NULL, resolved_by = NULL,
           corrected = false, corrected_snapshot = NULL,
           backend_dirty = true, correction_audit_id = NULL
     WHERE correction_audit_id = v_a.id;

    UPDATE admin_corrections SET reverted_at = now(), reverted_by = coalesce(p_actor, 'console')
     WHERE id = v_a.id;
    INSERT INTO applied_corrections (uid, corrected_at, matched_by, question_id, notes)
    VALUES ('admin-undo:' || v_a.question_id::text, now(), 'admin_console_undo',
            v_a.question_id, 'undo of audit ' || v_a.id::text);

    RETURN jsonb_build_object('ok', true, 'id', v_a.question_id, 'audit_id', v_a.id);
END
$fn$;
