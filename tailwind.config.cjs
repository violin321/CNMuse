module.exports = {
  darkMode: 'class',
  content: ['./app/templates/*.html', './app/static/*.js', '!./app/static/vue.global.prod.js'],
  theme: {
    extend: {
      fontFamily: {
        sans: ['-apple-system', 'BlinkMacSystemFont', 'SF Pro Text', 'SF Pro Display', 'PingFang SC', 'Microsoft YaHei', 'system-ui', 'sans-serif'],
        mono: ['SF Mono', 'ui-monospace', 'SFMono-Regular', 'Menlo', 'monospace'],
      },
      colors: {
        apple: {
          red: '#ff2d55', blue: '#007aff', green: '#34c759',
          amber: '#ff9500', yellow: '#ffcc00', gray: '#8e8e93',
        },
      },
    },
  },
};
