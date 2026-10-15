# Local options UI source iteration

Run the options frontend in a container with mounted source and Vite HMR:

```bash
docker compose -f docker/docker-compose.yml \
  -f docker/docker-compose.options-dev.yml --profile options \
  up -d --no-build --pull never --no-deps frontend frontend-options
```

The unified Local entry remains `http://127.0.0.1:5173/options/`. Port 5175's
root continues to redirect to Studio research. APIs still use Local backend;
the main Nginx proxy forwards Vite's WebSocket upgrades. This command only
recreates the two frontend containers, leaving broker and trading services intact.

The initial start installs locked frontend dependencies into a named Linux volume.
Source edits then hot-update without rebuilding an image. When dependencies
change, run `npm ci --ignore-scripts` inside `docker-frontend-options-1` and
restart that frontend container. Production Compose and Nginx image builds stay
unchanged; use this override for local development.
