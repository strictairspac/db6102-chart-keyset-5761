from migrations.v002_evidence_pages import create_compatibility_views, main, upgrade

__all__ = ["upgrade", "create_compatibility_views", "main"]

if __name__ == "__main__":
    raise SystemExit(main())
