---
applyTo: "**/*.{ts,tsx,js,jsx}"
description: "Use when editing TypeScript or JavaScript files in the Folium Next.js frontend."
---

- In Next.js App Router, files are Server Components by default. Any file using React hooks (`useState`, `useEffect`, `useMemo`, etc.) or hook-based UI primitives must include `"use client"` at the top.
- Hooks safety: In Next.js App Router, files are Server Components by default. Any file using React hooks (`useState`, `useEffect`, `useMemo`, etc.) or hook-based UI primitives must include `"use client"` at the top.
- Always ensure `"use client"` is at the top of files using client-side hooks or UI primitives.
- MUST NOT use React `useEffect` in Folium frontend code. Prefer server components for initial data, event handlers for user-triggered operations, and the repository's established data-fetching library when client revalidation is required.
- Frontend: TypeScript, Tailwind, shadcn/ui, SWR, Recharts, Framer Motion. Calls FastAPI via service layer; never hardcode API URLs.
- shadcn/ui primitives for new components; dashboard widgets in `frontend/src/components/dashboard/widgets/`.
- Gracefully handle API downtime (no crash on null/invalid). Keep domain models/types outside UI components and separate business logic from presentation. Put reusable client-side state and interaction logic in a custom hook when that improves separation; keep API calls in the service layer and avoid hooks for logic that belongs in a Server Component or server-side service. Shared types in `frontend/types/`.