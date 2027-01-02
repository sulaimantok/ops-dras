/** @type {import('tailwindcss').Config} */
export default {
  content: ["./index.html", "./src/**/*.{ts,tsx}"],
  corePlugins: {
    // Keep preflight disabled so app/static/css/style.css remains the sole reset
    // and legacy Jinja templates never suffer style drift.
    preflight: false,
  },
  theme: {
    extend: {
      colors: {
        canvas: "var(--bg)",
        panel: "var(--panel)",
        raised: "var(--raised)",
        line: "var(--line)",
        control: "var(--control)",
        ink: "var(--text)",
        muted: "var(--muted)",
        action: {
          DEFAULT: "var(--action)",
          hover: "var(--action-hover)",
          soft: "var(--action-soft)",
        },
        ok: {
          DEFAULT: "var(--ok)",
          bg: "var(--ok-bg)",
          line: "var(--ok-line)",
        },
        wait: {
          DEFAULT: "var(--wait)",
          bg: "var(--wait-bg)",
          line: "var(--wait-line)",
        },
        bad: {
          DEFAULT: "var(--bad)",
          bg: "var(--bad-bg)",
          line: "var(--bad-line)",
        },
        info: {
          DEFAULT: "var(--info)",
          bg: "var(--info-bg)",
          line: "var(--info-line)",
        },
        navy: "var(--navy)",
        focus: "var(--focus)",
      },
      borderRadius: {
        sm: "4px",
        DEFAULT: "var(--r)",
        md: "var(--r)",
        lg: "var(--r-panel)",
      },
    },
  },
  plugins: [],
};
