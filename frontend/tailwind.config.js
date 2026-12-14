/** @type {import('tailwindcss').Config} */
export default {
  content: [
    "./index.html",
    "./src/**/*.{js,ts,jsx,tsx}",
  ],
  darkMode: 'class',
  theme: {
    extend: {
      // Mattin AI v3 design tokens (Claude Design "Mattin AI.dc.html").
      // DEFAULT = light theme; `dark` = value to pair with the `dark:` variant.
		colors: {
		  canvas: {
			DEFAULT: '#ffffff', alt: '#f5f8f5',
			dark: '#111a14', 'alt-dark': '#162019'
		  },
		  surface: {
			DEFAULT: '#ffffff', tint: '#f2f7f3', hover: '#e7f1e9', ash: '#e1ebe3',
			dark: '#1c2920', 'tint-dark': '#203126', 'hover-dark': '#293e30',
		  },
		  line: {
			DEFAULT: '#dce7de', strong: '#b9ccbe',
			dark: '#364d3d', 'strong-dark': '#506c57'
		  },
		  ink: {
			DEFAULT: '#007a2c', on: '#ffffff',
			dark: '#69db89', 'on-dark': '#111a14',
			hover: '#005e22', 'hover-dark': '#8ee6a5'
		  },
		  fg: {
			DEFAULT: '#202923', secondary: '#435348', tertiary: '#596d60',
			faint: '#687c6e', faint2: '#aabdaf',
			dark: '#e9f4ec', 'secondary-dark': '#bed2c3', 'tertiary-dark': '#a4bbab',
			'faint-dark': '#90a898', 'faint2-dark': '#536c5a',
		  },
		  accent: {
			DEFAULT: '#00a532', dark: '#69db89'
		  },
		  bronze: {
			DEFAULT: '#087b34', strong: '#006426', bg: '#e4f5e8',
			'bg-soft': '#d8eedf', border: '#bce0c6',
			dark: '#83dfa0', 'strong-dark': '#a9edbc', 'bg-dark': '#233c2b',
			'bg-soft-dark': '#1c3023', 'border-dark': '#3d6748',
		  },
		  success: {
			DEFAULT: '#1f7a4d', strong: '#1f6a45', bg: '#eaf5ef', border: '#cfe6da',
			dark: '#5fd99b', 'strong-dark': '#8be6b8', 'bg-dark': '#132a1e', 'border-dark': '#25493a',
		  },
		  error: {
			DEFAULT: '#b23b2e', strong: '#7a2d23', bg: '#fbf1ef', border: '#e8c4bd',
			dark: '#ff9686', 'strong-dark': '#ffb3a6', 'bg-dark': '#2c1815', 'border-dark': '#5c2e28',
		  },
		  info: {
			DEFAULT: '#3a5573', strong: '#3a6ea5', bg: '#eef4fb', border: '#d7e4f2',
			dark: '#8fb8dd', 'strong-dark': '#b7d4ee', 'bg-dark': '#16232f', 'border-dark': '#33475c',
		  },
		  focus: {
			DEFAULT: '#007a2c', dark: '#69db89'
		  },
		  btCard: {
			DEFAULT: '#dce9df', bg: '#ffffff', border: '#dce7de', hover: '#007a2c',
			dark: '#293e30', 'bg-dark': '#293e30', 'border-dark': '#364d3d'
		  },
		  tableCab: {
			DEFAULT: '#e9f3eb', bg: '#e9f3eb', dark: '#293e30'
		  },
		  textImg: {
			DEFAULT: '#b6cebd', dark: '#536c5a'
		  },
		  code: {
          bg: '#1c1b18', text: '#f2efe9'
        },

      },
      fontFamily: {
        sans: ['Inter', 'ui-sans-serif', 'system-ui', '-apple-system', 'Segoe UI', 'Roboto', 'sans-serif'],
        display: ['"Space Grotesk"', 'Inter', 'ui-sans-serif', 'system-ui', 'sans-serif'],
      },
      animation: {
        'fade-in-up':    'fadeInUp 0.6s ease-out forwards',
        'fade-in-up-d1': 'fadeInUp 0.6s ease-out 0.1s forwards',
        'fade-in-up-d2': 'fadeInUp 0.6s ease-out 0.2s forwards',
        'fade-in-up-d3': 'fadeInUp 0.6s ease-out 0.35s forwards',
        'shake':         'shake 0.5s ease-in-out',
        'blob-drift-a':  'blobDriftA 14s ease-in-out infinite alternate',
        'blob-drift-b':  'blobDriftB 18s ease-in-out infinite alternate',
        'shimmer':       'shimmer 3s linear infinite',
        // Playground streaming animations
        'slide-in-left':  'slideInLeft 0.3s ease-out forwards',
        'slide-in-right': 'slideInRight 0.3s ease-out forwards',
        'fade-in':        'fadeIn 0.2s ease-out forwards',
        'typing-dots':    'typingDots 1.4s ease-in-out infinite',
        'pulse-glow':     'pulseGlow 2s ease-in-out infinite',
        'blink-cursor':   'blinkCursor 1s step-end infinite',
        'tool-spin':      'toolSpin 1s linear infinite',
      },
      keyframes: {
        fadeInUp: {
          '0%':   { opacity: '0', transform: 'translateY(22px)' },
          '100%': { opacity: '1', transform: 'translateY(0)' },
        },
        shake: {
          '0%, 100%':              { transform: 'translateX(0)' },
          '10%, 30%, 50%, 70%, 90%': { transform: 'translateX(-6px)' },
          '20%, 40%, 60%, 80%':    { transform: 'translateX(6px)' },
        },
        blobDriftA: {
          '0%':   { transform: 'translate(0px, 0px) scale(1)' },
          '50%':  { transform: 'translate(30px, -20px) scale(1.08)' },
          '100%': { transform: 'translate(-20px, 15px) scale(0.95)' },
        },
        blobDriftB: {
          '0%':   { transform: 'translate(0px, 0px) scale(1)' },
          '50%':  { transform: 'translate(-25px, 20px) scale(1.05)' },
          '100%': { transform: 'translate(20px, -15px) scale(0.97)' },
        },
        shimmer: {
          '0%':   { backgroundPosition: '-200% center' },
          '100%': { backgroundPosition: '200% center' },
        },
        // Playground streaming keyframes
        slideInLeft: {
          '0%':   { opacity: '0', transform: 'translateX(-12px)' },
          '100%': { opacity: '1', transform: 'translateX(0)' },
        },
        slideInRight: {
          '0%':   { opacity: '0', transform: 'translateX(12px)' },
          '100%': { opacity: '1', transform: 'translateX(0)' },
        },
        fadeIn: {
          '0%':   { opacity: '0' },
          '100%': { opacity: '1' },
        },
        typingDots: {
          '0%, 80%, 100%': { opacity: '0.3', transform: 'scale(0.8)' },
          '40%':           { opacity: '1',   transform: 'scale(1)' },
        },
        pulseGlow: {
          '0%, 100%': { opacity: '0.6', boxShadow: '0 0 4px rgba(99,102,241,0.3)' },
          '50%':      { opacity: '1',   boxShadow: '0 0 12px rgba(99,102,241,0.5)' },
        },
        blinkCursor: {
          '0%, 100%': { opacity: '1' },
          '50%':      { opacity: '0' },
        },
        toolSpin: {
          '0%':   { transform: 'rotate(0deg)' },
          '100%': { transform: 'rotate(360deg)' },
        },
      },
    },
  },
  plugins: [],
}
