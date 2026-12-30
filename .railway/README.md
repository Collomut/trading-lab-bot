# Trial service on Railway

The [service definition](railway.ts) describes the Trial dashboard and its storage volume. It covers one service in a larger project. The research observer and market recorder are managed separately.

| Setting | Value |
| --- | --- |
| Deployment branch | `testnet-prelaunch-safeguards` |
| Startup | `python start.py` |
| Health check | `/health/liveness` |
| Persistent directory | `/app/data` |
| Replicas | 1 |

[Startup](../start.py) runs the storage preflight before launching the dashboard. A passing health check confirms that the web process responds. Check account reconciliation separately.

Keep credentials in service variables. Review any infrastructure plan against the full Railway project before applying changes, especially changes to volumes or services outside this definition.

The Node dependencies at the repository root support the Railway configuration. The trading application and its tests use Python.
