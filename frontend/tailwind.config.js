/** @type {import('tailwindcss').Config} */
export default {
  content: [
    "./index.html",
    "./src/**/*.{js,ts,jsx,tsx}"
  ],
  theme: {
    extend: {
      fontFamily: {
        sans: ['Inter', 'sans-serif'],
        mono: ['JetBrains Mono', 'monospace'],
      },
      colors: {
        darkBg: "#06090D",
        darkCard: "#0E121B",
        darkBorder: "#1D2433",
        neonGreen: "#10B981",
        neonBlue: "#3B82F6",
        neonRed: "#EF4444",
        neonYellow: "#F59E0B",
      },
      boxShadow: {
        'glass': '0 8px 32px 0 rgba(0, 0, 0, 0.45)',
        'glow-green': '0 0 20px rgba(16, 185, 129, 0.2)',
        'glow-blue': '0 0 20px rgba(59, 130, 246, 0.2)',
        'glow-red': '0 0 20px rgba(239, 68, 68, 0.2)',
        'glow-yellow': '0 0 20px rgba(245, 158, 11, 0.2)',
      }
    }
  },
  plugins: []
}
