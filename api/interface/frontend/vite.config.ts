import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

export default defineConfig({
  plugins: [react()],
  build: {
    rollupOptions: {
      output: {
        // Split the lazy plotting library at dependency boundaries.
        manualChunks: {
          react: ["react", "react-dom/client"],
          "plotly-drawing": ["plotly.js/src/components/drawing/index.js"],
          "plotly-interaction": ["plotly.js/src/components/selections/select.js"],
        },
      },
    },
  },
  server: {
    proxy: {
      "/api": "http://127.0.0.1:8000",
    },
  },
});

