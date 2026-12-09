import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

// In development the browser talks only to Vite (localhost:5173), and Vite forwards
// /api to the FastAPI server. Same origin for the browser means no CORS setup and
// no API URL to configure while developing. Server-Sent Events pass through the
// proxy unbuffered, so streamed answers still arrive word by word.
export default defineConfig({
  plugins: [react(), tailwindcss()],
  server: {
    port: 5173,
    proxy: {
      "/api": { target: "http://127.0.0.1:8001", changeOrigin: true },
    },
  },
});
