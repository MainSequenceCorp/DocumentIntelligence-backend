# documentintelligence-backend

This repository holds a Python project and a Vite site:

- `api/` is the FastAPI application. The Python project (`pyproject.toml`,
  `src/`) is at the repository root.
- `web/` is the Vite + React site. Its package manifest, lockfile, source and
  configuration are all inside `web/`, and nothing in it imports from outside
  that folder.

## Quickstart



```bash
# from the repo root
pip install -e .
# or, if uv is available:
uv pip install -e .
```

The scaffold intentionally does not generate `requirements.txt` or `uv.lock`.
Dependency policy belongs to the code repository and can be added explicitly when needed.

## FastAPI application

The starter API is [api/app/main.py](api/app/main.py). Its location is part of
the Main Sequence discovery contract: deployable FastAPI applications use
`api/<name>/main.py` from the CodeRepository root. Keep the application under `api/` so
CodeRepository resource discovery can find it and associate it with the pushed Git
commit used by the CodeRepository image.

Run the starter locally from the CodeRepository root:

```bash
uvicorn api.app.main:app --host 127.0.0.1 --port 8001
```

## Site

The site is in [web/](web/). Run it locally with Node and npm:

```bash
cd web
npm ci
npm run dev
```

## Deployment

Creating the repository deploys nothing. The platform deploys what the workflow
files in `.mainsequence/workflows/` declare. Commit a file there with these
declarations to deploy the API and the site:

```yaml
api_version: "3.0.0"
name: release
resources:
  - key: api
    kind: fastapi
    spec:
      source_path: api/app/main.py
      automatic_deployment: true
  - key: web
    kind: static_site
    spec:
      name: Web
      framework: vite
      root_directory: web
      source_scope: root_directory
      automatic_deployment: true
```

With `source_scope: root_directory`, the site build receives only the files
under `web/` and runs `npm ci` there, so keep `web/package-lock.json` committed.
The API image is built from the whole repository.
