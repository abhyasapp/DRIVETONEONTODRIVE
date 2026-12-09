/* Runs review/admin_functions.sql against a real Postgres (PGlite, WASM) and
 * exercises the merge/delete paths the hosted console uses.
 *
 *   npm install --no-save @electric-sql/pglite      (once, at the repo root)
 *   node tests/test_admin_sql.mjs
 *
 * PGLITE_MODULE can point at a different install, which keeps the repo free of
 * a permanent Node dependency:
 *   PGLITE_MODULE=.tmp/pglite/node_modules/@electric-sql/pglite/dist/index.cjs
 */
import { readFileSync } from 'node:fs';
import { fileURLToPath, pathToFileURL } from 'node:url';
import path from 'node:path';
import vm from 'node:vm';

const here = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(here, '..');

async function loadPglite() {
  const explicit = process.env.PGLITE_MODULE;
  const candidates = explicit
    ? [explicit.startsWith('.') ? path.resolve(root, explicit) : explicit]
    : ['@electric-sql/pglite', path.join(root, 'node_modules', '@electric-sql', 'pglite')];
  let lastError;
  for (const candidate of candidates) {
    try {
      const specifier = candidate.startsWith('/') || /^[A-Za-z]:/.test(candidate)
        ? pathToFileURL(candidate).href
        : candidate;
      return await import(specifier);
    } catch (error) { lastError = error; }
  }
  throw new Error(`PGlite is not installed (${lastError && lastError.message}). `
    + 'Run: npm install --no-save @electric-sql/pglite');
}

vm.runInThisContext(readFileSync(path.join(root, 'review', 'sqlsplit.js'), 'utf8'));
vm.runInThisContext(readFileSync(path.join(root, 'review', 'identity.js'), 'utf8'));
const Identity = globalThis.AbhyasIdentity;

const { PGlite } = await loadPglite();
const db = new PGlite();

const failures = [];
let checks = 0;
function check(label, condition, detail) {
  checks += 1;
  if (!condition) failures.push(`${label}${detail === undefined ? '' : `\n  got: ${JSON.stringify(detail)}`}`);
}
const rows = async (sql, params = []) => (await db.query(sql, params)).rows;

const SCHEMA = `
CREATE TABLE chapters (id bigserial PRIMARY KEY, chapter_key text, chapter_name text, level_id bigint);
CREATE TABLE books (id bigserial PRIMARY KEY, chapter_id bigint REFERENCES chapters(id), book_name text);
CREATE TABLE files (id bigserial PRIMARY KEY, book_id bigint REFERENCES books(id), subtopic text, file_id text);
CREATE TABLE subtopics (id bigserial PRIMARY KEY, chapter_id bigint REFERENCES chapters(id), code text, title text);
CREATE TABLE questions (
    id bigserial PRIMARY KEY,
    question_number integer,
    question_text text,
    options jsonb,
    correct_index integer,
    correct_text text,
    explanation text,
    quality_score real DEFAULT 0,
    identity_key text,
    source_identity text,
    source_question_key text,
    identity_version smallint,
    canonical_id bigint,
    corrected_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    file_ref_id bigint REFERENCES files(id),
    stable_qn_id text,
    raw jsonb
);
CREATE TABLE question_subtopics (
    id bigserial PRIMARY KEY,
    question_id bigint REFERENCES questions(id) ON DELETE CASCADE,
    subtopic_id bigint REFERENCES subtopics(id),
    confidence real,
    matched_keywords jsonb,
    classified_by text
);
CREATE TABLE question_images (
    id bigserial PRIMARY KEY,
    question_id bigint REFERENCES questions(id) ON DELETE CASCADE,
    mime_type text,
    data_base64 text,
    position integer
);
CREATE TABLE dedupe_review_candidates (
    id bigserial PRIMARY KEY,
    chapter_id integer NOT NULL,
    q1_id bigint NOT NULL,
    q2_id bigint NOT NULL,
    stem_score real NOT NULL,
    options_score real NOT NULL,
    q1_identity_key text,
    q2_identity_key text,
    status text NOT NULL DEFAULT 'pending',
    review_note text,
    created_at timestamptz NOT NULL DEFAULT now(),
    reviewed_at timestamptz,
    UNIQUE (q1_id, q2_id),
    CHECK (q1_id < q2_id),
    CHECK (status IN ('pending', 'merged', 'rejected'))
);
CREATE TABLE levels (id bigserial PRIMARY KEY, level_key text, label text);
CREATE TABLE applied_corrections (
    uid text NOT NULL, corrected_at timestamptz NOT NULL,
    applied_at timestamptz NOT NULL DEFAULT now(), matched_by text,
    question_id bigint, file_id text, before_identity text, after_identity text,
    notes text, PRIMARY KEY (uid, corrected_at)
);
CREATE TABLE correction_source_aliases_v2 (
    alias_id bigserial PRIMARY KEY,
    chapter_id integer NOT NULL,
    source_identity text NOT NULL,
    source_location text NOT NULL,
    source_number text NOT NULL DEFAULT '',
    question_text text NOT NULL,
    options jsonb NOT NULL,
    correct_index integer,
    correct_text text,
    explanation text,
    identity_key text NOT NULL,
    quality_score real NOT NULL DEFAULT 0,
    corrected_at timestamptz NOT NULL DEFAULT now()
);
`;

for (const statement of globalThis.AbhyasSql.split(SCHEMA)) {
  await db.exec(statement);
}

const ddl = readFileSync(path.join(root, 'review', 'admin_functions.sql'), 'utf8');
const statements = globalThis.AbhyasSql.split(ddl);
for (const statement of statements) await db.exec(statement);
check('admin_functions.sql splits into executable statements', statements.length >= 4,
  statements.length);

await db.exec(`
INSERT INTO chapters (id, chapter_key, chapter_name) VALUES (1, '1', 'Surveying'), (2, '2', 'Hydraulics');
INSERT INTO books (id, chapter_id, book_name) VALUES (1, 1, 'Sunil Sah'), (2, 2, 'RK Shrestha');
INSERT INTO files (id, book_id, subtopic, file_id) VALUES
    (1, 1, 'Chain survey', 'drive-1'), (2, 2, 'Flow', 'drive-2');
INSERT INTO subtopics (id, chapter_id, code, title) VALUES
    (1, 1, 'cs1', 'Chain survey'),
    (2, 2, 'h1', 'Flow'),
    (3, 1, 'mixedqn', 'Unclassified'),
    (4, 2, 'mixedqn', 'Unclassified');
`);

const NEWTON = JSON.stringify(['Newton', 'Joule', 'Watt', 'Pascal']);
async function insertQuestion({ chapter = 1, fileRef = 1, identity = 'aaa', sourceIdentity = 'bbb',
  text = 'What is the unit of force?', options = NEWTON, index = 0, correctText = 'Newton',
  quality = 10, corrected = null, number = 1, sourceKey = 'n:1' }) {
  const result = await rows(`
    INSERT INTO questions (question_number, question_text, options, correct_index, correct_text,
        explanation, quality_score, identity_key, source_identity, source_question_key,
        identity_version, corrected_at, file_ref_id, raw)
    VALUES ($1,$2,$3::jsonb,$4,$5,'because', $6,$7,$8,$9,2,$10,$11,$12::jsonb)
    RETURNING id`,
  [number, text, options, index, correctText, quality, identity, sourceIdentity, sourceKey,
    corrected, fileRef, JSON.stringify({ q: text, options })]);
  return result[0].id;
}

const keeper = await insertQuestion({ quality: 30, corrected: '2026-01-01T00:00:00Z', number: 1 });
const twin = await insertQuestion({ quality: 33, number: 2 });
const lowerQ = await insertQuestion({ quality: 5, number: 3, sourceKey: 'n:3' });
const blankA = await insertQuestion({ index: null, correctText: null, quality: 0, number: 4 });
const blankB = await insertQuestion({ index: null, correctText: null, quality: 0, number: 5 });
const conflict = await insertQuestion({ index: 1, correctText: 'Joule', quality: 20, number: 6 });

await db.exec(`
INSERT INTO question_subtopics (question_id, subtopic_id, confidence, matched_keywords, classified_by)
VALUES (${keeper}, 1, 0.9, '[]'::jsonb, 'keyword'),
       (${twin}, 2, 0.4, '[]'::jsonb, 'gemini'),
       (${twin}, 1, 0.3, '[]'::jsonb, 'gemini');
INSERT INTO question_images (question_id, mime_type, data_base64, position)
VALUES (${keeper}, 'image/png', 'AAAA', 0), (${twin}, 'image/png', 'BBBB', 0);
INSERT INTO dedupe_review_candidates (chapter_id, q1_id, q2_id, stem_score, options_score)
VALUES (1, ${keeper}, ${twin}, 99, 99);
`);

// -- answer key matches the Python/JS answer identity --------------------------
const SIGHT = JSON.stringify(['foresight', 'intermediate sight', 'back-sight', 'any sight']);
const RANGE = JSON.stringify(['2-3%', '5-10%', '10-15%', 'none']);

const answerKeySql = async (text, index, options) => {
  const value = await rows('SELECT abhyas_answer_key($1,$2,$3::jsonb) AS k', [text, index, options]);
  return value[0].k;
};
const compare = async (vector) => {
  const sql = await answerKeySql(vector.text, vector.index, JSON.stringify(JSON.parse(vector.options)));
  const js = Identity.answerKey(vector.text, vector.index, JSON.parse(vector.options));
  check(`abhyas_answer_key parity for ${JSON.stringify(vector)}`, sql === js, { sql, js });
};
for (const vector of [
  { text: 'Newton', index: 0, options: NEWTON },
  { text: null, index: 1, options: NEWTON },
  { text: 'Joule', index: 0, options: NEWTON },
  { text: null, index: null, options: NEWTON },
  { text: null, index: 5, options: NEWTON },
  { text: '  newton ', index: null, options: NEWTON },
  { text: null, index: null, options: '[]' },
  // typographic hyphen joined vs spaced vs absent must collapse to one key;
  // a numeric range must keep its hyphen
  { text: 'back-sight', index: null, options: SIGHT },
  { text: 'back - sight', index: null, options: SIGHT },
  { text: null, index: 2, options: SIGHT },
  { text: 'back sight', index: 2, options: SIGHT },
  { text: '5-10%', index: null, options: RANGE },
  { text: '5 - 10%', index: null, options: RANGE },
  { text: '1-2 m', index: null, options: RANGE },
]) {
  await compare(vector);
}
check('hyphenated and spaced answer agree',
  await answerKeySql('back-sight', null, SIGHT) === await answerKeySql('back sight', null, SIGHT));
check('numeric range keeps its hyphen',
  (await answerKeySql('5-10%', null, RANGE)) !== (await answerKeySql('510%', null, RANGE)));

// -- group merge --------------------------------------------------------------
const group = await rows('SELECT abhyas_merge_exact_group(1, $1) AS result', ['aaa']);
const groupResult = group[0].result;
check('group merge keeps one copy per verified answer', groupResult.merged === 2, groupResult);
check('group merge leaves unanswered and conflicting copies for review',
  groupResult.retained === 4, groupResult);

const survivors = await rows('SELECT id, correct_text, correct_index FROM questions WHERE identity_key=$1 ORDER BY id', ['aaa']);
check('keeper is the corrected, highest-quality copy',
  survivors[0].id === keeper, { survivors: survivors.map(row => row.id), keeper });
check('answer-conflicting copy survived', survivors.some(row => row.id === conflict));

const movedTopics = await rows('SELECT subtopic_id FROM question_subtopics WHERE question_id=$1 ORDER BY subtopic_id', [keeper]);
check('subtopic links moved to the keeper and de-duplicated',
  movedTopics.map(row => Number(row.subtopic_id)).join(',') === '1,2', movedTopics);

const movedImages = await rows('SELECT data_base64, position FROM question_images WHERE question_id=$1 ORDER BY position', [keeper]);
check('images moved to the keeper with new positions',
  movedImages.length === 2 && movedImages[0].data_base64 === 'AAAA'
  && movedImages[1].data_base64 === 'BBBB', movedImages);

const audits = await rows(`SELECT canonical_id, deleted_id, reason, snapshot FROM dedup_deletions
  WHERE signature=$1 ORDER BY id`, ['aaa']);
check('every merge writes an audit row', audits.length === 2, audits.length);
check('audit row keeps the deleted question snapshot',
  audits.every(row => row.snapshot && row.snapshot.question && row.snapshot.question.id), audits[0]);
check('audit records the keeper', audits.every(row => Number(row.canonical_id) === keeper), audits[0].canonical_id);

const tombstones = await rows(`SELECT identity_key, keeper_id FROM dedupe_source_tombstones
  WHERE deleted_question_id=$1 ORDER BY identity_key`, [twin]);
check('source tombstones cover both the source and content identity',
  tombstones.map(row => row.identity_key).join(',') === 'aaa,bbb'
  && tombstones.every(row => Number(row.keeper_id) === keeper), tombstones);

const staleCandidate = await rows('SELECT status, review_note FROM dedupe_review_candidates WHERE q2_id=$1', [twin]);
check('pending review pair closed when its question is merged',
  staleCandidate.length === 0 || staleCandidate[0].status === 'rejected', staleCandidate);

// -- guards -------------------------------------------------------------------
async function expectError(label, promise, fragment) {
  try {
    await promise;
    check(label, false, 'no error raised');
  } catch (error) {
    check(label, String(error.message).includes(fragment), error.message);
  }
}

const otherChapter = await insertQuestion({ fileRef: 2, number: 7 });
await expectError('refuses a cross-chapter merge',
  db.query('SELECT abhyas_merge_questions($1,$2)', [keeper, otherChapter]), 'same chapter');
await expectError('refuses to merge an unanswered copy',
  db.query('SELECT abhyas_merge_questions($1,$2)', [keeper, blankA]), 'valid, consistent answer');
await expectError('refuses to merge conflicting answers',
  db.query('SELECT abhyas_merge_questions($1,$2)', [keeper, conflict]), 'answers differ too much');
await expectError('refuses a missing question',
  db.query('SELECT abhyas_merge_questions($1,$2)', [keeper, 999999]), 'no longer exists');
await expectError('refuses an empty identity group merge',
  db.query('SELECT abhyas_merge_exact_group(2, $1)', ['nope']), 'no longer has multiple');

// -- delete -------------------------------------------------------------------
const deleted = await rows('SELECT abhyas_delete_question($1, $2) AS result', [blankB, 'test delete']);
check('delete reports the audit id', deleted[0].result.ok && deleted[0].result.audit_id, deleted[0].result);
const gone = await rows('SELECT count(*)::int AS n FROM questions WHERE id=$1', [blankB]);
check('delete removes the row', gone[0].n === 0, gone[0]);
const deletionAudit = await rows('SELECT question_id, snapshot, reason FROM review_deletions WHERE question_id=$1', [blankB]);
check('delete keeps a restorable snapshot',
  deletionAudit.length === 1 && deletionAudit[0].snapshot.question.id === blankB, deletionAudit);

const withChildren = await insertQuestion({ number: 9 });
await db.exec(`INSERT INTO question_subtopics (question_id, subtopic_id, confidence) VALUES (${withChildren}, 1, 0.5);
  INSERT INTO question_images (question_id, mime_type, data_base64, position) VALUES (${withChildren}, 'image/png', 'CCCC', 0);`);
await db.query('SELECT abhyas_delete_question($1)', [withChildren]);
const orphanTopics = await rows('SELECT count(*)::int AS n FROM question_subtopics WHERE question_id=$1', [withChildren]);
const orphanImages = await rows('SELECT count(*)::int AS n FROM question_images WHERE question_id=$1', [withChildren]);
check('delete removes child rows', orphanTopics[0].n === 0 && orphanImages[0].n === 0,
  { topics: orphanTopics[0].n, images: orphanImages[0].n });
await expectError('delete refuses a missing question',
  db.query('SELECT abhyas_delete_question($1)', [blankB]), 'no longer exists');

// -----------------------------------------------------------------------------
// The queries index.html runs. They are copied verbatim from the page so a
// renamed column or a broken join fails here instead of in the browser.
// -----------------------------------------------------------------------------
await db.exec(`
INSERT INTO levels (id, level_key) VALUES (1, 'level5'), (2, 'level7');
UPDATE chapters SET level_id = 1 WHERE id = 1;
UPDATE chapters SET level_id = 2 WHERE id = 2;
INSERT INTO questions (question_number, question_text, options, correct_index, correct_text,
    explanation, quality_score, identity_key, source_identity, source_question_key,
    identity_version, file_ref_id)
VALUES (21, 'Console smoke question?', '["Newton","Joule","Watt","Pascal"]'::jsonb, 0, 'Newton',
        'because', 30, 'ccc', 'ddd', 'n:21', 2, 1),
       (22, 'Console smoke question?', '["Newton","Joule","Watt","Pascal"]'::jsonb, 0, 'Newton',
        '', 0, 'ccc', 'ddd', 'n:22', 2, 1),
       (23, 'Second console question', '["A"]'::jsonb, NULL, NULL, '', 0, 'eee', NULL, 'n:23', 2, 1);
INSERT INTO question_subtopics (question_id, subtopic_id, confidence, classified_by)
SELECT id, 1, 0.8, 'keyword' FROM questions WHERE identity_key IN ('ccc', 'eee');
`);

const OPTION_COUNT = "(CASE WHEN jsonb_typeof(options) = 'array' THEN jsonb_array_length(options) ELSE 0 END)";
const UNANSWERED = "correct_index IS NULL AND coalesce(btrim(correct_text), '') = ''";

const consoleQueries = [
  ['overview stats', `
    SELECT count(*)::int AS questions,
           count(DISTINCT identity_key)::int AS identities,
           count(*) FILTER (WHERE ${UNANSWERED})::int AS unanswered,
           count(*) FILTER (WHERE correct_index IS NOT NULL AND ${OPTION_COUNT} > 0
                 AND (correct_index < 0 OR correct_index >= ${OPTION_COUNT}))::int AS out_of_range,
           count(*) FILTER (WHERE ${OPTION_COUNT} = 0)::int AS empty_options,
           count(*) FILTER (WHERE coalesce(btrim(explanation), '') = '')::int AS no_explanation,
           count(*) FILTER (WHERE corrected_at IS NOT NULL)::int AS corrected
    FROM questions WHERE canonical_id IS NULL`, []],
  ['overview counts', `
    SELECT (SELECT count(*) FROM chapters)::int AS chapters,
           (SELECT count(*) FROM subtopics)::int AS subtopics,
           (SELECT count(*) FROM files)::int AS files,
           (SELECT count(*) FROM question_images)::int AS images,
           (SELECT count(*) FROM applied_corrections)::int AS corrections,
           (SELECT count(*) FROM dedup_deletions)::int AS merges`, []],
  ['level breakdown', `
    SELECT l.level_key AS name, count(DISTINCT q.id)::int AS total
    FROM levels l
    JOIN chapters c ON c.level_id = l.id
    JOIN books b ON b.chapter_id = c.id
    JOIN files f ON b.id = f.book_id
    JOIN questions q ON q.file_ref_id = f.id
    WHERE q.canonical_id IS NULL
    GROUP BY 1 ORDER BY 1`, []],
  ['classification breakdown', `
    SELECT coalesce(classified_by, '(none)') AS source, count(*)::int AS total
    FROM question_subtopics GROUP BY 1 ORDER BY 2 DESC LIMIT 8`, []],
  ['merge reasons', `
    SELECT reason, count(*)::int AS total FROM dedup_deletions GROUP BY 1 ORDER BY 2 DESC LIMIT 8`, []],
  ['duplicate group count', `
    SELECT count(*)::int AS n FROM (
      SELECT c.id, q.identity_key FROM questions q
      JOIN files f ON f.id = q.file_ref_id
      JOIN books b ON b.id = f.book_id
      JOIN chapters c ON c.id = b.chapter_id
      WHERE q.identity_key IS NOT NULL AND q.canonical_id IS NULL
      GROUP BY 1, 2 HAVING count(*) > 1) grouped`, []],
  ['duplicate group list', `
    SELECT q.identity_key, c.id AS chapter_id, c.chapter_name,
           count(*)::int AS copies, min(q.id) AS sample_id, min(q.question_text) AS sample
    FROM questions q
    JOIN files f ON f.id = q.file_ref_id
    JOIN books b ON b.id = f.book_id
    JOIN chapters c ON c.id = b.chapter_id
    WHERE q.identity_key IS NOT NULL AND q.canonical_id IS NULL
    GROUP BY 1, 2, 3 HAVING count(*) > 1
    ORDER BY copies DESC, sample_id
    LIMIT 50 OFFSET $1`, [0]],
  ['duplicate group detail', `
    SELECT q.id, q.question_number, q.question_text, q.options, q.correct_index,
           q.correct_text, q.explanation, q.quality_score::float AS quality_score,
           q.corrected_at, b.book_name, f.subtopic
    FROM questions q
    LEFT JOIN files f ON f.id = q.file_ref_id
    LEFT JOIN books b ON b.id = f.book_id
    LEFT JOIN chapters c ON c.id = b.chapter_id
    WHERE q.identity_key = $1 AND c.id = $2 AND q.canonical_id IS NULL
    ORDER BY q.id`, ['ccc', 1]],
  ['near-duplicate queue', `
    SELECT d.id, d.chapter_id, d.q1_id, d.q2_id,
           d.stem_score::float AS stem_score, d.options_score::float AS options_score,
           d.status, c.chapter_name,
           q1.question_text AS q1_text, q1.options AS q1_options,
           q1.correct_index AS q1_correct_index, q1.correct_text AS q1_correct_text,
           q1.explanation AS q1_explanation,
           q2.question_text AS q2_text, q2.options AS q2_options,
           q2.correct_index AS q2_correct_index, q2.correct_text AS q2_correct_text,
           q2.explanation AS q2_explanation
    FROM dedupe_review_candidates d
    JOIN questions q1 ON q1.id = d.q1_id
    JOIN questions q2 ON q2.id = d.q2_id
    LEFT JOIN chapters c ON c.id = d.chapter_id
    WHERE d.status = $1
    ORDER BY d.stem_score DESC, d.options_score DESC, d.id
    LIMIT 20 OFFSET $2`, ['pending', 0]],
  ['near-duplicate count', `SELECT count(*)::int AS n FROM dedupe_review_candidates WHERE status = $1`, ['pending']],
  ['question search count', `SELECT count(*)::int AS n FROM questions q
      LEFT JOIN files f ON f.id = q.file_ref_id
      LEFT JOIN books b ON b.id = f.book_id
      LEFT JOIN chapters c ON c.id = b.chapter_id
      LEFT JOIN levels l ON l.id = c.level_id WHERE q.canonical_id IS NULL AND q.question_text ILIKE $1
        AND l.level_key = $2 AND q.correct_index IS NULL AND coalesce(btrim(q.correct_text), '') = ''`, ['%sms%', 'level5']],
  ['question search page', `
    SELECT q.id, q.question_number, q.question_text, q.options, q.correct_index,
           q.correct_text, q.explanation, q.quality_score::float AS quality_score,
           q.corrected_at, b.book_name, c.chapter_name, l.level_key, f.subtopic,
           (SELECT count(*) FROM questions x
            JOIN files xf ON xf.id = x.file_ref_id
            JOIN books xb ON xb.id = xf.book_id
            JOIN chapters xc ON xc.id = xb.chapter_id
            WHERE x.identity_key = q.identity_key AND xc.id = c.id
              AND x.canonical_id IS NULL)::int AS copies
    FROM questions q
      LEFT JOIN files f ON f.id = q.file_ref_id
      LEFT JOIN books b ON b.id = f.book_id
      LEFT JOIN chapters c ON c.id = b.chapter_id
      LEFT JOIN levels l ON l.id = c.level_id WHERE q.canonical_id IS NULL AND q.question_text ILIKE $1
        AND l.level_key = $2
    ORDER BY q.id DESC
    LIMIT 25 OFFSET $3`, ['%console%', 'level5', 0]],
  ['editor lookup', `
    SELECT q.id, q.stable_qn_id, q.question_number, q.question_text, q.options, q.correct_index,
           q.correct_text, q.explanation, q.identity_key, q.source_identity,
           q.source_question_key,
           q.raw, b.book_name, f.subtopic, c.id AS chapter_id, c.chapter_name
    FROM questions q
    LEFT JOIN files f ON f.id = q.file_ref_id
    LEFT JOIN books b ON b.id = f.book_id
    LEFT JOIN chapters c ON c.id = b.chapter_id
    WHERE q.id = $1`, [1]],
  ['level filter list', 'SELECT level_key FROM levels ORDER BY 1', []],
  ['answer conflict count', `
    SELECT count(*)::int AS conflicting FROM (
      SELECT c.id AS chapter, q.identity_key
      FROM questions q
      JOIN files f ON f.id = q.file_ref_id
      JOIN books b ON b.id = f.book_id
      JOIN chapters c ON c.id = b.chapter_id
      WHERE q.identity_key IS NOT NULL AND q.canonical_id IS NULL
      GROUP BY 1, 2 HAVING count(*) > 1
        AND count(DISTINCT abhyas_answer_key(q.correct_text, q.correct_index, q.options)) > 1) groups`, []],
  ['bulk merge dry run', 'SELECT abhyas_merge_agreeing_candidates($1, true) AS result', [100000]],
  ['reject candidate', `UPDATE dedupe_review_candidates SET status = 'rejected', reviewed_at = now(), review_note = coalesce(review_note, 'reviewer: not duplicate') WHERE id = $1`, [1]],
  ['candidate merge lookup', `SELECT q1_id, q2_id, q1_identity_key, q2_identity_key
        FROM dedupe_review_candidates WHERE id = $1`, [1]],
  ['record candidate merge', `UPDATE dedupe_review_candidates SET status = 'merged', reviewed_at = now(),
        review_note = 'merged into #' || $2 WHERE id = $1`, [1, 2]],
];

for (const [label, query, params] of consoleQueries) {
  try {
    const result = await db.query(query, params);
    check(`console query: ${label}`, true, result.rows.length);
  } catch (error) {
    check(`console query: ${label}`, false, error.message);
  }
}

// -- bulk merge of agreeing pairs ----------------------------------------------
// Three queued pairs: one whose answers differ only by a typographic hyphen
// (must merge), one with genuinely conflicting answers (must stay), one with a
// missing answer (must stay).
const SIGHT_OPTIONS = JSON.stringify(['foresight', 'intermediate sight', 'back sight', 'any sight']);
const agreeLow = await insertQuestion({
  text: 'The first reading after setting up a level is', options: SIGHT_OPTIONS,
  index: 2, correctText: null, quality: 10, identity: 'bulk-agree-1', number: 41,
  sourceIdentity: 'bulk-agree-1', sourceKey: 'bulk:41'
});
const agreeHigh = await insertQuestion({
  text: 'The first reading after setting up a level is', options: SIGHT_OPTIONS,
  index: 2, correctText: 'back-sight', quality: 25, identity: 'bulk-agree-2', number: 42,
  sourceIdentity: 'bulk-agree-2', sourceKey: 'bulk:42'
});
const conflictLow = await insertQuestion({
  text: 'Which reading determines the height of the instrument?', options: SIGHT_OPTIONS,
  index: 2, correctText: null, quality: 10, identity: 'bulk-conflict-1', number: 43,
  sourceIdentity: 'bulk-conflict-1', sourceKey: 'bulk:43'
});
const conflictHigh = await insertQuestion({
  text: 'Which reading determines the height of the instrument?', options: SIGHT_OPTIONS,
  index: 0, correctText: null, quality: 12, identity: 'bulk-conflict-2', number: 44,
  sourceIdentity: 'bulk-conflict-2', sourceKey: 'bulk:44'
});
const emptyOne = await insertQuestion({
  text: 'A level is set up and read immediately', options: SIGHT_OPTIONS,
  index: null, correctText: null, quality: 0, identity: 'bulk-empty-1', number: 45,
  sourceIdentity: 'bulk-empty-1', sourceKey: 'bulk:45'
});
const emptyTwo = await insertQuestion({
  text: 'A level is set up and read immediately', options: SIGHT_OPTIONS,
  index: 1, correctText: null, quality: 4, identity: 'bulk-empty-2', number: 46,
  sourceIdentity: 'bulk-empty-2', sourceKey: 'bulk:46'
});
await db.exec(`
INSERT INTO dedupe_review_candidates (chapter_id, q1_id, q2_id, stem_score, options_score)
VALUES (1, ${agreeLow}, ${agreeHigh}, 99, 99),
       (1, ${conflictLow}, ${conflictHigh}, 97, 97),
       (1, ${emptyOne}, ${emptyTwo}, 95, 95);
`);

const dryRun = (await rows('SELECT abhyas_merge_agreeing_candidates($1, true) AS result', [1000]))[0].result;
check('bulk dry run counts only pairs with one identical answer', dryRun.matched === 1, dryRun);
check('bulk dry run merges nothing', dryRun.merged === 0, dryRun);
check('bulk dry run leaves every question in place',
  Number((await rows('SELECT count(*)::int AS n FROM questions WHERE identity_key LIKE $1', ['bulk-%']))[0].n) === 6,
  dryRun);

const bulk = (await rows('SELECT abhyas_merge_agreeing_candidates($1, false) AS result', [1000]))[0].result;
check('bulk merge merges the agreeing pair', bulk.merged === 1, bulk);
check('bulk merge refuses nothing it selected', bulk.failed === 0, bulk);
check('bulk merge leaves no agreeing pair behind', bulk.remaining === 0, bulk);

const survivorsBulk = await rows('SELECT id FROM questions WHERE identity_key LIKE $1 ORDER BY id', ['bulk-%']);
const survivorIds = survivorsBulk.map(row => Number(row.id));
check('bulk merge keeps the higher-quality copy', survivorIds.includes(Number(agreeHigh)) && !survivorIds.includes(Number(agreeLow)), survivorIds);
check('bulk merge keeps conflicting and unanswered pairs',
  survivorIds.includes(Number(conflictLow)) && survivorIds.includes(Number(conflictHigh))
  && survivorIds.includes(Number(emptyOne)) && survivorIds.includes(Number(emptyTwo)), survivorIds);

const bulkAudit = await rows(`SELECT canonical_id, deleted_id, reason FROM dedup_deletions
  WHERE signature = 'bulk' ORDER BY id`);
check('bulk merge writes an audit row with the keeper',
  bulkAudit.length === 1 && Number(bulkAudit[0].canonical_id) === Number(agreeHigh)
  && Number(bulkAudit[0].deleted_id) === Number(agreeLow), bulkAudit);

const bulkTombstone = await rows(`SELECT deleted_question_id, keeper_id FROM dedupe_source_tombstones
  WHERE reason = 'bulk_agreeing'`);
check('bulk merge tombstones the merged source row',
  bulkTombstone.length >= 1 && Number(bulkTombstone[0].keeper_id) === Number(agreeHigh), bulkTombstone);

const candidateStates = await rows(`SELECT q1_id, status, review_note FROM dedupe_review_candidates
  WHERE q1_id IN (${agreeLow}, ${conflictLow}, ${emptyOne}) ORDER BY q1_id`);
check('bulk merge marks the merged pair and leaves the others pending',
  candidateStates.length === 3
  && candidateStates[0].status === 'merged'
  && /bulk merged into/.test(candidateStates[0].review_note)
  && candidateStates[1].status === 'pending'
  && candidateStates[2].status === 'pending', candidateStates);

const limited = (await rows('SELECT abhyas_merge_agreeing_candidates(0, true) AS result'))[0].result;
check('bulk merge honours a zero limit', limited.matched === 0, limited);

// -- typo-tolerant answer equivalence ------------------------------------------
const equivalent = async (a, b) =>
  (await rows('SELECT abhyas_answers_equivalent($1, $2) AS same', [a, b]))[0].same;
check('typo in an answer is the same answer',
  await equivalent('gnattchart', 'ganttchart') === true);
check('one-letter typo in a long answer is the same answer',
  await equivalent('perfomancesecuritymoney', 'performancesecuritymoney') === true);
check('opposite words are never the same answer',
  await equivalent('increase', 'decrease') === false);
check('short answers must match exactly',
  await equivalent('rad', 'rod') === false);
check('different numbers are never the same answer',
  await equivalent('23%ofestmatedamount', '34%ofquotedamount') === false);
check('numbers separated by a typo still match',
  await equivalent('23%ofestmatedamount', '23%ofestimatedamount') === true);
check('answer with a different magnitude is not equivalent',
  await equivalent('40m', '400m') === false);
check('answer key keeps a superscript symbol',
  await answerKeySql('i = 2/5 mr\u00b2', null, '[]') === 'i=2/5mr\u00b2',
  await answerKeySql('i = 2/5 mr\u00b2', null, '[]'));
check('a superscript is part of the answer',
  await equivalent('i=2/5mr\u00b2', 'i=2/5mr') === false);
check('identical formulas still match',
  await equivalent('i=2/5mr\u00b2', 'i=2/5mr\u00b2') === true);

const CHART_OLD = JSON.stringify(['Gnatt chart', 'milestone chart', 'pi chart', 'none']);
const CHART_NEW = JSON.stringify(['Gantt chart', 'milestone chart', 'pi chart', 'none']);
const typoOld = await insertQuestion({
  text: 'Jobs going ahead of schedule are shown in', options: CHART_OLD, index: 0,
  correctText: null, quality: 10, identity: 'typo-1', number: 51,
  sourceIdentity: 'typo-1', sourceKey: 'typo:51'
});
const typoNew = await insertQuestion({
  text: 'Jobs going ahead of schedule are shown in', options: CHART_NEW, index: 0,
  correctText: null, quality: 12, identity: 'typo-2', number: 52,
  sourceIdentity: 'typo-2', sourceKey: 'typo:52'
});
const typoMerge = await rows('SELECT abhyas_merge_questions($1, $2) AS result', [typoNew, typoOld]);
check('merge accepts answers that differ only by a typo',
  typoMerge[0].result.ok === true, typoMerge[0].result);
check('merge keeps the better copy of the typo pair',
  Number((await rows('SELECT count(*)::int AS n FROM questions WHERE id = $1', [typoNew]))[0].n) === 1);

const OPPOSITE_OLD = JSON.stringify(['increase workable', 'decrease workable']);
const OPPOSITE_NEW = JSON.stringify(['decrease workable', 'increase workable']);
const oppositeOld = await insertQuestion({
  text: 'Entrained air in concrete', options: OPPOSITE_OLD, index: 0,
  correctText: null, quality: 10, identity: 'opp-1', number: 53,
  sourceIdentity: 'opp-1', sourceKey: 'opp:53'
});
const oppositeNew = await insertQuestion({
  text: 'Entrained air in concrete', options: OPPOSITE_NEW, index: 0,
  correctText: null, quality: 12, identity: 'opp-2', number: 54,
  sourceIdentity: 'opp-2', sourceKey: 'opp:54'
});
try {
  await rows('SELECT abhyas_merge_questions($1, $2)', [oppositeNew, oppositeOld]);
  check('merge still refuses opposite answers', false, 'merge was allowed');
} catch (error) {
  check('merge still refuses opposite answers', /answers differ too much/.test(error.message), error.message);
}

// -- 80% similarity: a merge a reviewer clicks by hand -------------------------
const similarity = async (a, b) =>
  Number((await rows('SELECT abhyas_answer_similarity($1, $2) AS s', [a, b]))[0].s);
const mergeable = async (a, b) =>
  (await rows('SELECT abhyas_answers_mergeable($1, $2) AS m', [a, b]))[0].m;

const BASE = 'abcdefghijklmnopqrst';   // 20 letters
const CLOSE = 'abcdqfghiqklmnqpqrst';  // 3 letters wrong: 85% alike, same ends
const TYPO = 'abcdqfghijklmnopqrst';   // 1 letter wrong
const FAR = 'abcdqfgqijqlmqopzrst';    // 5 letters wrong: 75% alike
check('similarity is 1 for identical answers', await similarity(BASE, BASE) === 1);
check('similarity counts the wrong letters',
  Math.abs(await similarity(BASE, CLOSE) - 0.85) < 1e-9, await similarity(BASE, CLOSE));
check('a typo is already equivalent', await equivalent(BASE, TYPO) === true);
check('85% similar answers may be merged by hand', await mergeable(BASE, CLOSE) === true);
check('answers below 80% stay blocked',
  await mergeable(BASE, FAR) === false);
check('opposites that look close stay blocked',
  await mergeable('increaseworkable', 'decreaseworkable') === false);
check('unanswered answers are never mergeable',
  await mergeable('__unanswered__', '__unanswered__') === false);

const NEAR_OLD = JSON.stringify([BASE, 'second', 'third', 'fourth']);
const NEAR_NEW = JSON.stringify([CLOSE, 'second', 'third', 'fourth']);
const nearOld = await insertQuestion({
  text: 'Answers 85% alike, same document', options: NEAR_OLD, index: 0,
  correctText: null, quality: 10, identity: 'near-1', number: 61,
  sourceIdentity: 'near-1', sourceKey: 'near:61'
});
const nearNew = await insertQuestion({
  text: 'Answers 85% alike, same document', options: NEAR_NEW, index: 0,
  correctText: null, quality: 12, identity: 'near-2', number: 62,
  sourceIdentity: 'near-2', sourceKey: 'near:62'
});
const nearMerge = await rows('SELECT abhyas_merge_questions($1, $2) AS result', [nearNew, nearOld]);
check('a merge clicked by hand accepts answers 80% alike',
  nearMerge[0].result.ok === true, nearMerge[0].result);

// The editor's save path, including the source-correction alias.
const edited = await rows('SELECT id, identity_key FROM questions WHERE identity_key = $1', ['ccc']);
const editedId = edited[0].id;
const newIdentity = await Identity.identity('Console smoke question, corrected?', ['Newton', 'Joule']);
const location = await Identity.sourceLocationKey('Sunil Sah', 'Chain survey');
try {
  await db.query(`
        UPDATE questions
           SET question_text = $1, options = $2::jsonb, correct_index = $3,
               correct_text = $4, explanation = $5, identity_key = $6,
               source_identity = coalesce(source_identity, $7),
               identity_version = 2, corrected_at = now(), quality_score = $8
         WHERE id = $9`,
  ['Console smoke question, corrected?', JSON.stringify(['Newton', 'Joule']), 0, 'Newton',
    'because', newIdentity, 'ccc', 30, editedId]);
  await db.query(`
            INSERT INTO correction_source_aliases_v2
              (chapter_id, source_identity, source_location, source_number, question_text,
               options, correct_index, correct_text, explanation, identity_key,
               quality_score, corrected_at)
            VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7, $8, $9, $10, $11, now())`,
  [1, 'ccc', location, '21', 'Console smoke question, corrected?',
    JSON.stringify(['Newton', 'Joule']), 0, 'Newton', 'because', newIdentity, 30]);
  const alias = await rows('SELECT identity_key, source_location FROM correction_source_aliases_v2');
  check('editor save writes the correction alias',
    alias.length === 1 && alias[0].identity_key === newIdentity && alias[0].source_location === location,
    alias);
  const updated = await rows('SELECT identity_key, identity_version, corrected_at FROM questions WHERE id = $1', [editedId]);
  check('editor save rewrites the identity and marks the question corrected',
    updated[0].identity_key === newIdentity && Number(updated[0].identity_version) === 2
    && updated[0].corrected_at !== null, updated[0]);
} catch (error) {
  check('editor save path', false, error.message);
}

// ---- direct correction by qn id (abhyas_apply_correction) -----------------
try {
  await db.exec(`INSERT INTO files (id, book_id, subtopic, file_id) VALUES (900, 1, 'Direct', 'drv-direct')
    ON CONFLICT DO NOTHING`);
  const mk = async (text, qn) => (await rows(`INSERT INTO questions
      (question_text, options, correct_index, correct_text, identity_key, source_identity, file_ref_id, stable_qn_id)
      VALUES ($1, '["A","B","C"]'::jsonb, 1, 'B', 'old-ident', 'src-ident', 900, $2) RETURNING id`, [text, qn]))[0].id;
  const live = await mk('Direct fix target', '50011.110001');
  const merged = await mk('Direct fix duplicate', '50011.110002');
  await db.query('UPDATE questions SET canonical_id = $1 WHERE id = $2', [live, merged]);

  const opts = ['Alpha', 'Beta', 'Gamma'];
  const ident = await Identity.identity('Direct fix target, corrected', opts);
  const location = await Identity.sourceLocationKey('Sunil Sah', 'Direct');
  const apply = ref => rows(`SELECT abhyas_apply_correction($1,$2,$3::jsonb,$4,$5,$6,$7,$8,$9,$10,$11,$12) AS r`,
    [ref, 'Direct fix target, corrected', JSON.stringify(opts), 2, 'why', ident, 'src-ident', 40, location, '7', 'typo', 'tester']);

  const byQn = (await apply('50011.110001'.toUpperCase()))[0].r;
  check('apply by public qn id (case-insensitive) succeeds', byQn.ok === true && Number(byQn.id) === Number(live), byQn);
  const after = (await rows('SELECT question_text, correct_index, correct_text, identity_key, corrected_at FROM questions WHERE id=$1', [live]))[0];
  check('apply rewrites text, answer and identity', after.question_text === 'Direct fix target, corrected'
    && after.correct_index === 2 && after.correct_text === 'Gamma' && after.identity_key === ident && after.corrected_at !== null, after);

  const viaMerged = (await apply(String(merged)))[0].r;
  check('a merged-away id resolves to the canonical row',
    Number(viaMerged.id) === Number(live) && viaMerged.canonical_hops === 1, viaMerged);

  const aliases = await rows('SELECT source_number FROM correction_source_aliases_v2 WHERE source_identity = $1', ['src-ident']);
  check('repeat corrections keep ONE alias per source question', aliases.length === 1, aliases);
  const audit = await rows('SELECT before_snapshot, actor FROM admin_corrections WHERE question_id = $1 ORDER BY id', [live]);
  check('audit snapshots every apply', audit.length === 2 && audit[0].before_snapshot.question_text === 'Direct fix target' && audit[0].actor === 'tester', audit);
  const applied = await rows("SELECT uid FROM applied_corrections WHERE uid = $1", ['admin:' + live]);
  check('applied_corrections is written', applied.length === 2, applied);

  const bad = async (label, args) => {
    let failed = false;
    try { await rows(`SELECT abhyas_apply_correction($1,$2,$3::jsonb,$4,$5,$6,$7,$8)`, args); } catch { failed = true; }
    check(label, failed);
  };
  await bad('unknown qn id is rejected', ['nope.1', 't', JSON.stringify(opts), 0, '', 'i', 's', 1]);
  await bad('out-of-range answer is rejected', [String(live), 't', JSON.stringify(opts), 3, '', 'i', 's', 1]);
  await bad('blanking an existing answer is rejected', [String(live), 't', JSON.stringify(opts), null, '', 'i', 's', 1]);
  await bad('empty option is rejected', [String(live), 't', JSON.stringify(['A', ' ']), 0, '', 'i', 's', 1]);
  await bad('single option is rejected', [String(live), 't', JSON.stringify(['A']), 0, '', 'i', 's', 1]);
  const still = (await rows('SELECT question_text FROM questions WHERE id=$1', [live]))[0];
  check('rejected calls leave the question untouched', still.question_text === 'Direct fix target, corrected', still);

  // ---- reports are closed by the correction, and reopened by the undo ----
  // separate questions, so the audit chain of `live` below stays untouched
  const mk2 = async (text, qn) => (await rows(`INSERT INTO questions
      (question_text, options, correct_index, correct_text, identity_key, source_identity, file_ref_id, stable_qn_id)
      VALUES ($1, '["A","B","C"]'::jsonb, 1, 'B', 'old-ident-2', 'src-ident-2', 900, $2) RETURNING id`, [text, qn]))[0].id;
  const rl = await mk2('Report target', '50011.110011');
  const rm = await mk2('Report target duplicate', '50011.110012');
  await db.query('UPDATE questions SET canonical_id = $1 WHERE id = $2', [rl, rm]);
  await db.exec(`INSERT INTO reported_questions (id, qid, status, reported_at, reason) VALUES
    ('rep-live',   ${rl},   'open', now() - interval '2 days', 'wrong answer'),
    ('rep-merged', ${rm}, 'open', now() - interval '2 days', 'typo'),
    ('rep-future', ${rl},   'open', now() + interval '1 day',  'filed after the fix'),
    ('rep-done',   ${rl},   'resolved', now() - interval '3 days', 'already closed')`);
  const withReports = (await apply(String(rl)))[0].r;
  const closed = (withReports.reports_resolved || []).slice().sort();
  check('a correction closes open reports for the question and its merged duplicates',
    JSON.stringify(closed) === JSON.stringify(['rep-live', 'rep-merged']), withReports);
  const repRows = await rows("SELECT id, status, corrected, backend_dirty, corrected_snapshot FROM reported_questions ORDER BY id");
  const rep = Object.fromEntries(repRows.map(r => [r.id, r]));
  check('closed reports are flagged for push-back with the corrected snapshot',
    rep['rep-live'].status === 'resolved' && rep['rep-live'].corrected === true
    && rep['rep-live'].backend_dirty === true && rep['rep-live'].corrected_snapshot.includes('Gamma'), rep['rep-live']);
  check('reports filed after the correction and already-resolved ones are untouched',
    rep['rep-future'].status === 'open' && rep['rep-done'].backend_dirty === false, [rep['rep-future'], rep['rep-done']]);
  const reconciled = (await rows('SELECT abhyas_reconcile_reports(NULL) AS r'))[0].r;
  check('global reconcile is idempotent once everything is closed', reconciled.length === 0, reconciled);
  // regression: a stale backend answers "open" after the push; the pipeline
  // re-closes the report and must keep its link to the admin correction
  await db.exec(`UPDATE reported_questions SET status='open', resolved_at=NULL, corrected=false,
                   backend_dirty=false WHERE id='rep-live'`);
  const reclosed = (await rows("SELECT abhyas_reconcile_reports(NULL, 'pipeline') AS r"))[0].r;
  const link = (await rows("SELECT correction_audit_id FROM reported_questions WHERE id='rep-live'"))[0].correction_audit_id;
  check('a pipeline re-close keeps the link to the admin correction',
    reclosed.includes('rep-live') && link !== null, { reclosed, link });
  const lastAudit = (await rows('SELECT max(id) AS m FROM admin_corrections WHERE question_id=$1', [rl]))[0].m;
  await rows('SELECT abhyas_revert_correction($1)', [lastAudit]);
  const afterUndo = Object.fromEntries((await rows("SELECT id, status, backend_dirty FROM reported_questions")).map(r => [r.id, r]));
  check('undo reopens exactly the reports that correction closed',
    afterUndo['rep-live'].status === 'open' && afterUndo['rep-merged'].status === 'open'
    && afterUndo['rep-done'].status === 'resolved' && afterUndo['rep-live'].backend_dirty === true, afterUndo);
  await db.exec("DELETE FROM reported_questions");

  // ---- undo ----
  const a2 = (await rows('SELECT max(id) AS m FROM admin_corrections WHERE question_id=$1', [live]))[0].m;
  let blocked = false;
  const first = (await rows('SELECT min(id) AS m FROM admin_corrections WHERE question_id=$1', [live]))[0].m;
  try { await rows('SELECT abhyas_revert_correction($1)', [first]); } catch { blocked = true; }
  check('only the newest correction can be undone', blocked);
  const undone = (await rows('SELECT abhyas_revert_correction($1, $2) AS r', [a2, 'tester']))[0].r;
  check('undo succeeds', undone.ok === true, undone);
  const back = (await rows('SELECT question_text, correct_index, identity_key FROM questions WHERE id=$1', [live]))[0];
  check('undo restores text, answer and identity of the previous state',
    back.question_text === 'Direct fix target, corrected' && back.correct_index === 2 && back.identity_key === ident, back);
  let twice = false;
  try { await rows('SELECT abhyas_revert_correction($1)', [a2]); } catch { twice = true; }
  check('an undo cannot be repeated', twice);
  const undoAlias = await rows('SELECT count(*)::int AS n FROM correction_source_aliases_v2 WHERE source_identity=$1', ['src-ident']);
  check('undo keeps exactly the restored previous alias', undoAlias[0].n === 1, undoAlias);
  const undoFirst = (await rows('SELECT abhyas_revert_correction($1) AS r', [first]))[0].r;
  const orig = (await rows('SELECT question_text, correct_index, identity_key FROM questions WHERE id=$1', [live]))[0];
  check('undoing the first correction returns the question to its original text',
    undoFirst.ok === true && orig.question_text === 'Direct fix target' && orig.correct_index === 1 && orig.identity_key === 'old-ident', orig);
  const noAlias = await rows('SELECT count(*)::int AS n FROM correction_source_aliases_v2 WHERE source_identity=$1', ['src-ident']);
  check('undoing the first correction removes its source alias', noAlias[0].n === 0, noAlias);

  // the console's "Recent corrections" query, taken verbatim from index.html
  const html = readFileSync(path.join(root, 'index.html'), 'utf8');
  const m = html.match(/SELECT id, question_id, stable_qn_id, created_at[\s\S]*?ORDER BY id DESC LIMIT 30/);
  check('console history query is present in index.html', Boolean(m));
  if (m) {
    const hist = await rows(m[0].replace('${corrWhere}', ''));
    check('history query runs, exposes note/source_recorded, and flags nothing undoable once everything is undone',
      hist.length >= 2 && hist.every(r => 'note' in r && 'source_recorded' in r)
      && hist.filter(r => r.undoable === true).length === 0, hist.map(r => [r.id, r.undoable]));
  }

  // verbatim editor query includes stable_qn_id
  const edMatch = html.match(/SELECT q\.id, q\.stable_qn_id, q\.question_number, q\.question_text, q\.options, q\.correct_index,\s+q\.correct_text, q\.explanation, q\.identity_key[\s\S]*?WHERE q\.id = \$1/);
  check('openEditor query selects stable_qn_id', Boolean(edMatch));
  if (edMatch) {
    const edRow = (await rows(edMatch[0], [live]))[0];
    check('openEditor returns stable_qn_id', edRow && edRow.stable_qn_id === '50011.110001', edRow);
  }

  // ---- Merge preserves reported_questions.qid and dedup_deletions reconciles reports ----
  const mkMerge = await rows(`INSERT INTO questions
      (question_text, options, correct_index, correct_text, identity_key, source_identity, file_ref_id, corrected_at)
      VALUES ('Keep for rep merge', '["X","Y"]'::jsonb, 0, 'X', 'm-k', 'm-k', 900, now()) RETURNING id`);
  const mergeKeeper = mkMerge[0].id;
  const mkDup = await rows(`INSERT INTO questions
      (question_text, options, correct_index, correct_text, identity_key, source_identity, file_ref_id)
      VALUES ('Dup for rep merge', '["X","Y"]'::jsonb, 0, 'X', 'm-d', 'm-d', 900) RETURNING id`);
  const mergeDup = mkDup[0].id;
  const mkHist = await rows(`INSERT INTO questions
      (question_text, options, correct_index, correct_text, identity_key, source_identity, file_ref_id)
      VALUES ('Historical deleted dup', '["X","Y"]'::jsonb, 0, 'X', 'm-h', 'm-h', 900) RETURNING id`);
  const histDeletedId = mkHist[0].id;
  await db.exec(`DELETE FROM questions WHERE id = ${histDeletedId}`);
  await db.query(`INSERT INTO dedup_deletions (signature, canonical_id, deleted_id, reason) VALUES ('manual', $1, $2, 'exact')`,
    [mergeKeeper, histDeletedId]);

  await db.exec(`INSERT INTO reported_questions (id, qid, status, reported_at, reason) VALUES
    ('rep-on-dup', ${mergeDup}, 'open', now() - interval '1 day', 'typo'),
    ('rep-on-hist', ${histDeletedId}, 'open', now() - interval '1 day', 'wrong_answer')`);
  await rows('SELECT abhyas_merge_questions($1, $2, $3, $4) AS r', [mergeKeeper, mergeDup, 'review', 'manual']);
  const repDupAfter = (await rows(`SELECT qid FROM reported_questions WHERE id = 'rep-on-dup'`))[0];
  check('abhyas_merge_questions repoints reported_questions.qid to keeper',
    Number(repDupAfter.qid) === Number(mergeKeeper), repDupAfter);

  const resolvedViaDedup = (await rows(`SELECT abhyas_reconcile_reports(NULL, 'console') AS r`))[0].r;
  check('abhyas_reconcile_reports closes both repointed and historical dedup_deletions reports',
    resolvedViaDedup.includes('rep-on-dup') && resolvedViaDedup.includes('rep-on-hist'), resolvedViaDedup);

  const resolvedDeletedRef = (await rows(`SELECT question_id, hops FROM abhyas_resolve_question($1)`, [String(histDeletedId)]))[0];
  check('abhyas_resolve_question follows dedup_deletions to live keeper',
    resolvedDeletedRef && Number(resolvedDeletedRef.question_id) === Number(mergeKeeper) && Number(resolvedDeletedRef.hops) === 1,
    resolvedDeletedRef);
  await db.exec("DELETE FROM reported_questions");

  // ---- Classify deferred tab SQL & abhyas_transfer_deferred ----------------
  await db.exec("UPDATE levels SET label = 'Level 5' WHERE id = 1; UPDATE levels SET label = 'Level 7' WHERE id = 2;");
  const defOne = await insertQuestion({ fileRef: 1, text: 'Deferred ch1 q1', number: 101, sourceKey: 'def:1', identity: 'def-1' });
  const defTwo = await insertQuestion({ fileRef: 1, text: 'Auto mixed ch1 q2', number: 102, sourceKey: 'def:2', identity: 'def-2' });
  const defThree = await insertQuestion({ fileRef: 2, text: 'Deferred ch2 q3', number: 103, sourceKey: 'def:3', identity: 'def-3' });
  const defMerged = await insertQuestion({ fileRef: 1, text: 'Merged duplicate deferred', number: 104, sourceKey: 'def:4', identity: 'def-4' });
  await db.query('UPDATE questions SET canonical_id = $1 WHERE id = $2', [defOne, defMerged]);
  await db.exec(`
    INSERT INTO question_subtopics (question_id, subtopic_id, confidence, classified_by)
    VALUES (${defOne}, 3, 0, 'deferred'),
           (${defTwo}, 3, 0, 'auto'),
           (${defThree}, 4, 0, 'deferred'),
           (${defMerged}, 3, 0, 'deferred');
  `);

  const defLevelsSql = html.match(/SELECT id, level_key, label FROM levels ORDER BY id/);
  const defChaptersSql = html.match(/SELECT c\.id, c\.chapter_key, c\.chapter_name, l\.level_key[\s\S]*?ORDER BY l\.id, c\.id/);
  const defSubsSql = html.match(/SELECT id, code, title FROM subtopics WHERE chapter_id = \$1 AND code <> 'mixedqn' ORDER BY id/);
  const defListMatch = html.match(/SELECT qs\.question_id, q\.stable_qn_id,[\s\S]*?LIMIT \$\{DEFERRED_PAGE\} OFFSET \$\$\{params\.length \+ 1\}/);
  const defMoveMatch = html.match(/const DEFERRED_MOVE_SQL = `([\s\S]*?)`;/);
  check('deferred SQL statements present in index.html', Boolean(defLevelsSql && defChaptersSql && defSubsSql && defListMatch && defMoveMatch));

  if (defLevelsSql && defChaptersSql && defSubsSql && defListMatch && defMoveMatch) {
    const lvls = await rows(defLevelsSql[0]);
    const chaps = await rows(defChaptersSql[0].replace('${where}', ''));
    const ch1Subs = await rows(defSubsSql[0], [1]);
    check('deferred levels & chapters queries run', lvls.length === 2 && chaps.length === 2, { lvls, chaps });
    check('deferred subtopics exclude mixedqn', ch1Subs.length === 1 && ch1Subs[0].code === 'cs1', ch1Subs);

    const defListSql = defListMatch[0]
      .replace('${wsql}', "WHERE st.code = 'mixedqn' AND q.canonical_id IS NULL")
      .replace('${DEFERRED_PAGE}', '25')
      .replace('$${params.length + 1}', '$1');
    const listedDef = await rows(defListSql, [0]);
    check('deferred list query excludes merged canonical copies', listedDef.length === 3 && !listedDef.some(r => Number(r.question_id) === Number(defMerged)), listedDef);

    // Cross-chapter move must do nothing (subtopic 1 belongs to chapter 1, defThree belongs to chapter 2)
    const crossMove = (await rows(defMoveMatch[1], [1, [defThree]]))[0];
    check('DEFERRED_MOVE_SQL blocks cross-chapter move', crossMove.moved === 0 && crossMove.deduped === 0, crossMove);

    // Moving to mixedqn itself must do nothing
    const mixedMove = (await rows(defMoveMatch[1], [3, [defOne]]))[0];
    check('DEFERRED_MOVE_SQL blocks mixedqn target', mixedMove.moved === 0 && mixedMove.deduped === 0, mixedMove);

    // Move defTwo ('auto' in chapter 1) into subtopic 1
    const singleMove = (await rows(defMoveMatch[1], [1, [defTwo]]))[0];
    check('DEFERRED_MOVE_SQL moves same-chapter mixedqn question', singleMove.moved === 1, singleMove);
    const afterSingle = (await rows('SELECT subtopic_id, classified_by, confidence, matched_keywords FROM question_subtopics WHERE question_id = $1', [defTwo]))[0];
    check('moved row is manual with null confidence/keywords',
      Number(afterSingle.subtopic_id) === 1 && afterSingle.classified_by === 'manual' && afterSingle.confidence === null && afterSingle.matched_keywords === null,
      afterSingle);

    // abhyas_transfer_deferred: moves defOne (deferred in ch1) and leaves defThree (ch2) untouched
    let mixedErr = false;
    try { await rows('SELECT abhyas_transfer_deferred(3)'); } catch { mixedErr = true; }
    check('abhyas_transfer_deferred rejects mixedqn target', mixedErr);
    const xfer = (await rows('SELECT abhyas_transfer_deferred(1, $1) AS r', ['tester']))[0].r;
    check('abhyas_transfer_deferred moves only chapter-matched deferred rows', xfer.moved === 1, xfer);
    const ch2Left = await rows('SELECT subtopic_id, classified_by FROM question_subtopics WHERE question_id = $1', [defThree]);
    check('other chapter deferred row stays untouched', Number(ch2Left[0].subtopic_id) === 4 && ch2Left[0].classified_by === 'deferred', ch2Left);
  }
} catch (error) {
  check('direct correction path', false, error.message);
}

if (failures.length) {
  console.error(`admin SQL FAILED (${failures.length}/${checks})`);
  for (const failure of failures) console.error(`- ${failure}`);
  process.exit(1);
}
console.log(`admin SQL OK: ${checks} checks passed against Postgres (PGlite)`);
