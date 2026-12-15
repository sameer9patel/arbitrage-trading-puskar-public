import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// Dev: proxy API to the AAT backend only (never the Pushkar backend).
export default defineConfig({
  plugins: [react()],
  server: {
    port: 18102,
    proxy: {
      "/api": "http://localhost:18101",
      "/health": "http://localhost:18101",
    },
  },
});
