# JARVIS Intelligence Command Centre (Frontend)

React + TypeScript + Vite + Tailwind CSS v4 + Zustand + Lucide + Recharts frontend for JARVIS.

## Production Mode (No Vite Server Required)

Build the static bundle once and serve it directly from FastAPI (`/dashboard`, `/assets/*`):

```bash
# From repo root OR frontend/
npm run build
```

Then start the JARVIS FastAPI backend (port `8000`) and open:
`http://127.0.0.1:8000/dashboard`

## Development Mode (Optional Vite HMR)

Requires the FastAPI backend running on `127.0.0.1:8000` (proxied for `/api`, `/health`, and `/ws`):

```bash
# From repo root OR frontend/
npm run dev
```

## Verification

```bash
npm run typecheck
npm run test
npm run build
```
