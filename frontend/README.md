# Frontend: Source Desk

The browser workspace for the Production RAG Service: upload documents, ask questions,
and check every answer against the passages it cites.

## Commands

```powershell
cd frontend
npm install        # once
npm run dev        # http://localhost:5173 (the API must run on http://127.0.0.1:8000)
npm run typecheck  # TypeScript only
npm run build      # type check + production build into dist/
```

In development, Vite forwards `/api` to the FastAPI server, so no CORS or URL setup is
needed. For a deployed build, set `VITE_API_BASE_URL` to the backend's public URL (see
`.env.example`) and add the frontend's URL to `CORS_ORIGINS` in `backend/app/config.py`.
`vercel.json` serves the single-page app on Vercel.

## Layout

| Path | Job |
| --- | --- |
| `src/api/` | Typed client (`client.ts`), types mirroring the backend schemas, React Query hooks |
| `src/state/` | Sign-in state (`auth.tsx`) and the streaming conversation (`useAsk.ts`) |
| `src/components/` | Documents, chat and evidence panels, sign-in, metrics, small UI parts |
| `src/lib/` | Formatting, safe answer parsing (citation chips), theme |

## Decisions

- **Streaming** uses `@microsoft/fetch-event-source`, because the browser's `EventSource`
  cannot send a POST body or an `Authorization` header. Automatic retries are off: a
  retry would ask the question, and pay for it, twice.
- **Answer text is never inserted as HTML.** It is parsed into paragraphs, bullets, bold
  runs and `[n]` markers; each marker becomes a button that scrolls to source n.
- **Images** are fetched with the bearer token and shown through object URLs, because
  `<img src>` cannot send headers.
- **Token storage**: memory plus `sessionStorage` (survives a reload, cleared with the
  tab). An httpOnly cookie would hide it from scripts but needs CSRF protection.
- **Right-to-left text**: questions, answers and passages use `dir="auto"`, so Urdu and
  Arabic render correctly (Bonus B).
