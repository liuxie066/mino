# Dependency Graph

Edges point from caller or adapter to the component it depends on.

```mermaid
flowchart LR
    subgraph Entrypoints["Entrypoints"]
        Mino["./mino"]
        Launcher["scripts/mino.py"]
        CLI["src/cli/main.py"]
        Admin["src/cli/admin_ops.py"]
        ServiceRunner["scripts/service.py"]
        Publisher["scripts/publish_daily_report.py"]
        SkillAPI["skill_api.py<br/>compat adapter"]
        RepairCLI["scripts/nav_history_repair.py"]
    end

    subgraph Service["Service Boundary"]
        ServiceClient["src/service/client.py"]
        HTTP["src/service/http.py"]
        PortfolioService["src/service/application.py"]
    end

    subgraph App["Application"]
        AppServices["src/app/*"]
    end

    subgraph Domain["Domain"]
        DomainServices["src/domain/*"]
        Models["src/models.py<br/>src/snapshot_models.py"]
        Utils["asset / time / reporting utils"]
    end

    subgraph Pricing["Pricing"]
        PriceFetcher["src/price_fetcher.py"]
        PriceService["src/pricing/service.py"]
        PriceProviders["src/pricing/providers/*"]
        PriceCache["src/pricing/cache.py"]
        Fx["src/pricing/fx.py"]
    end

    subgraph Storage["Storage"]
        SQLite["src/storage/sqlite/storage.py"]
        FeishuStorage["src/feishu_storage.py"]
        FeishuRepos["src/feishu/repositories/*"]
        FeishuClient["src/feishu_client.py"]
        LocalCache["src/local_cache.py"]
    end

    subgraph External["External"]
        Feishu["Feishu Bitable"]
        Quotes["Quote APIs"]
        Reports["reports / publish_root"]
    end

    Mino --> Launcher
    Launcher --> CLI
    CLI --> PortfolioService
    CLI --> Admin
    Admin --> ServiceClient
    Admin -.read fallback.-> PortfolioService
    Publisher --> ServiceClient
    Publisher -.direct fallback.-> PortfolioService
    ServiceRunner --> HTTP
    ServiceClient --> HTTP
    HTTP --> PortfolioService
    SkillAPI --> PortfolioService
    RepairCLI --> FeishuStorage

    PortfolioService --> AppServices
    PortfolioService --> SQLite
    PortfolioService --> FeishuStorage
    AppServices --> DomainServices
    AppServices --> Models
    AppServices --> PriceFetcher
    AppServices --> FeishuStorage

    DomainServices --> Models
    DomainServices --> Utils

    PriceFetcher --> PriceService
    PriceService --> PriceProviders
    PriceService --> PriceCache
    PriceService --> Fx
    PriceProviders --> Quotes
    Fx --> Quotes

    FeishuStorage --> FeishuRepos
    FeishuRepos --> FeishuClient
    FeishuRepos --> LocalCache
    FeishuClient --> Feishu
    Publisher --> Reports
```

## Important Directions

- Business commands use a local `PortfolioService` with SQLite or Feishu storage.
  Selected admin jobs use the HTTP client. Only eligible reads fall back
  automatically when the service is unavailable.
- `scripts/publish_daily_report.py` also follows service-first behavior and
  falls back to `PortfolioService` for local recovery.
- `skill_api.py` delegates inward to `PortfolioService` / app services and
  should not own new behavior.
- Feishu table logic belongs in `src/feishu/repositories/*`; mixins are only
  `FeishuStorage` facade methods.
- Read-only full report behavior belongs to `ReportQueryService`.
- Scheduled daily NAV behavior belongs to `DailyNavJobService`.

## Removed Or Legacy Paths

- The old full-report alias layer has been removed.
- `save_nav()`, `upsert_nav_bulk()`, and `update_nav_fields()` are removed.
- Public daily-report URL publishing is disabled; outputs are local artifacts
  with `public_url=null` and `public_url_status=disabled`.
- JSON config is no longer the normal configuration path. Use `config.yaml`;
  legacy JSON is only a direct migration input when explicitly referenced.
