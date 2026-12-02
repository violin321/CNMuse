    (() => {
      const params = new URLSearchParams(location.search);
      const next = params.get('next');
      document.getElementById('next-path').value = next && next.startsWith('/') && !next.startsWith('//') ? next : '/';
      if (params.get('changed') === '1') {
        const success = document.getElementById('login-success');
        success.style.display = 'block';
        success.style.background = 'rgba(52, 199, 89, .12)';
        success.style.borderColor = 'rgba(52, 199, 89, .18)';
        success.style.color = '#248a3d';
      }
      if (params.get('error') === 'credentials' || params.get('error') === 'expired' || params.get('error') === 'rate') {
        const error = document.getElementById('login-error');
        if (params.get('error') === 'expired') error.textContent = '登录页面已刷新，请重新输入账号密码。';
        if (params.get('error') === 'rate') error.textContent = '登录尝试过多，请稍后再试。';
        error.classList.add('visible');
        document.querySelector('input[name="username"]').setAttribute('aria-describedby', 'login-error');
      }
      const password = document.getElementById('login-password');
      const toggle = document.getElementById('password-toggle');
      toggle.addEventListener('click', () => {
        const showing = password.type === 'text';
        password.type = showing ? 'password' : 'text';
        toggle.setAttribute('aria-label', showing ? '显示密码' : '隐藏密码');
        password.focus({ preventScroll: true });
      });
      document.getElementById('login-form').addEventListener('submit', () => {
        const button = document.getElementById('submit-button');
        button.disabled = true;
        button.textContent = '正在登录…';
      });
    })();
