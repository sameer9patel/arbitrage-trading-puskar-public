import type { Config } from "tailwindcss";

export default {
  content: ["./index.html", "./src/**/*.{ts,tsx}"],
  theme: {
    extend: {
      colors: {
        terminal: { bg: "#0b0e13", panel: "#12161f", border: "#232a38", text: "#d7dee8", muted: "#7d8aa0" },
        up: "#22c55e",
        down: "#ef4444",
        warn: "#f59e0b",
      },
    },
  },
  plugins: [],
} satisfies Config;
