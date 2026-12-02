    (() => {
      const nativeFetch = window.fetch.bind(window);
      window.fetch = async (...args) => {
        const response = await nativeFetch(...args);
        if (response.status === 401) {
          const next = location.pathname + location.search + location.hash;
          location.replace('/login?next=' + encodeURIComponent(next));
        }
        return response;
      };
    })();
