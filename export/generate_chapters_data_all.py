#!/usr/bin/env python3
"""
generate_chapters_data_all.py -- compatibility shim
---------------------------------------------------
The generator now lives in export/generate_chapters_data.py (v9): Drive decides
levels, chapters, books and files; Neon adds the classified subtopics.

Kept so existing invocations (pipeline step "chapters", runbooks, cron) keep
working unchanged.

Usage:
    python -m export.generate_chapters_data_all
    python -m export.generate_chapters_data_all --dry-run
"""

from export.generate_chapters_data import main

if __name__ == "__main__":
    main()
