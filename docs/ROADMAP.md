# Roadmap

Open items only. Shipped work is described in the README and `docs/DESIGN.md`.

## Retention

- **Ordered-step cards** for derivations and procedures: reveal one step at a time
  ("what comes next?"), so each step is a retrieval.
- **Per-idea scheduling.** Key ideas share their topic's FSRS state; a twice-missed idea
  only spawns a drill card. Give each idea its own state.
- **Semantic interleaving.** The queue alternates topics; order by embedding distance
  so confusable neighbours meet in one session.
- **Show the save.** After a rating: "this was at ~64%; next dip in 18 days". A
  median-stability trend in Stats.

## Habit

- **Implementation intention.** One Settings sentence, "After I ___, I will review",
  used to phrase and time reminders.
- **Reminders beyond Windows.** Toasts need `winotify`; macOS and Linux have none.

## Models

- **Grading eval** (`tools/eval_grader.py`): frozen synthetic recalls built from the
  `seeds/` rubrics, scored per model for per-idea agreement, false-hit rate and latency.
  Then set the model ladder from its results.
- **Thinking-level discovery.** Read `thinking` from Ollama's `/api/show` once per model
  instead of guessing `think=false` and retrying.
- **Embed-model-aware vectors.** `embeddings.text_hash` covers the text only, so
  changing `EMBED_MODEL` silently mixes vector spaces. Hash or store the model name.
- **OpenAI-compatible backend.** One `base_url` + model setting for LM Studio,
  llama.cpp and MLX. Any hosted use keeps the People/Private gate, redaction and the
  audit log.

## Engineering

- **`learnings.is_active`.** Nothing in the app sets it to 0, yet most queries filter on
  it and two tests pin that. Drop the filter and the tests together, or add an archive
  feature that uses it.
- **N+1 queries.** Tags are fetched per topic and titles per queued card; every call
  opens a connection. Fine today, slow at a few thousand topics.
- **Versioned migrations.** Replace the `PRAGMA table_info` checks with a schema
  version before the schema grows further.
- **Session-scoped undo.** Undo pops the globally last review, even one from an earlier
  session.

Not planned: images (image cards, occlusion, photo sketch checks), Anki import, and
mobile/PWA. Diagrams are rarely used here, there are no Anki decks to bring in, and
the app is used at a desk.
