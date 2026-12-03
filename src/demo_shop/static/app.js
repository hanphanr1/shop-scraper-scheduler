(function () {
  "use strict";

  var CURRENCY_SYMBOLS = {
    EUR: "\u20ac",
    USD: "$",
    GBP: "\u00a3"
  };

  var PRODUCT_PATH_RE = /^\/product\/([A-Za-z0-9_-]{1,64})$/;

  var catalogueMain = document.getElementById("catalogue");
  var catalogueView = document.getElementById("catalogue-view");
  var detailView = document.getElementById("detail-view");
  var productGrid = document.getElementById("product-grid");
  var listStatus = document.getElementById("list-status");
  var listError = document.getElementById("list-error");
  var listRetryBtn = document.getElementById("list-retry");
  var loadMoreBtn = document.getElementById("load-more");
  var scrollSentinel = document.getElementById("scroll-sentinel");
  var homeLink = document.getElementById("home-link");

  if (!catalogueMain || !catalogueView || !detailView || !productGrid || !listStatus) {
    return;
  }

  var state = {
    pendingCursor: null,
    loading: false,
    done: false,
    hasError: false,
    started: false,
    marketDay: null,
    detailSeq: 0
  };

  var observer = null;

  function formatPrice(priceMinor, currency) {
    var symbol = CURRENCY_SYMBOLS[currency] || (currency + " ");
    var whole = Math.floor(priceMinor / 100);
    var frac = String(priceMinor % 100).padStart(2, "0");
    var wholeText = String(whole).replace(/\B(?=(\d{3})+(?!\d))/g, ",");
    return symbol + wholeText + "." + frac;
  }

  function formatStock(stock, stockQty) {
    if (stock === "out_of_stock") {
      return "Out of stock";
    }
    if (stock === "low_stock") {
      return "Only " + String(stockQty) + " left";
    }
    return "In stock";
  }

  function isPlainLeftClick(event) {
    return (
      event.button === 0 &&
      !event.metaKey &&
      !event.ctrlKey &&
      !event.shiftKey &&
      !event.altKey
    );
  }

  function createCard(item) {
    var article = document.createElement("article");
    article.className = "product-card";
    article.setAttribute("data-product-id", item.id);

    var titleEl = document.createElement("h2");
    titleEl.className = "product-title";

    var link = document.createElement("a");
    link.setAttribute("href", item.url);
    link.textContent = item.title;
    link.addEventListener("click", function (event) {
      if (!isPlainLeftClick(event)) {
        return;
      }
      event.preventDefault();
      navigateToDetail(item.id, item.url);
    });
    titleEl.appendChild(link);
    article.appendChild(titleEl);

    var brandEl = document.createElement("p");
    brandEl.className = "product-brand";
    brandEl.textContent = item.brand;
    article.appendChild(brandEl);

    if (typeof item.price_minor === "number") {
      var priceEl = document.createElement("p");
      priceEl.className = "product-price";
      priceEl.textContent = formatPrice(item.price_minor, item.currency);
      article.appendChild(priceEl);
    }

    var stockEl = document.createElement("p");
    stockEl.className = "product-stock stock-" + String(item.stock);
    stockEl.textContent = formatStock(item.stock, item.stock_qty);
    article.appendChild(stockEl);

    return article;
  }

  function renderEndMarker(total) {
    if (document.getElementById("end-of-list")) {
      return;
    }
    var marker = document.createElement("p");
    marker.id = "end-of-list";
    marker.className = "end-of-list";
    marker.setAttribute("data-total", String(total));
    marker.textContent = "Showing all " + String(total) + " products";
    listStatus.appendChild(marker);
  }

  function loadNextPage() {
    if (state.loading || state.done) {
      return;
    }
    state.loading = true;
    state.started = true;
    state.hasError = false;
    listError.hidden = true;
    loadMoreBtn.hidden = true;

    var url = "/api/products";
    if (state.pendingCursor !== null) {
      url += "?cursor=" + encodeURIComponent(state.pendingCursor);
    }

    fetch(url, { headers: { Accept: "application/json" } })
      .then(function (response) {
        if (!response.ok) {
          throw new Error("API status " + String(response.status));
        }
        return response.json();
      })
      .then(function (data) {
        if (
          !catalogueMain.hasAttribute("data-market-date") &&
          typeof data.market_date === "string"
        ) {
          catalogueMain.setAttribute("data-market-date", data.market_date);
        }
        if (state.marketDay === null && typeof data.market_day === "number") {
          state.marketDay = data.market_day;
        }

        var fragment = document.createDocumentFragment();
        var items = Array.isArray(data.items) ? data.items : [];
        for (var i = 0; i < items.length; i += 1) {
          fragment.appendChild(createCard(items[i]));
        }
        productGrid.appendChild(fragment);

        state.pendingCursor = data.next_cursor;
        state.loading = false;

        if (data.next_cursor === null) {
          state.done = true;
          loadMoreBtn.hidden = true;
          if (observer !== null) {
            observer.disconnect();
          }
          renderEndMarker(data.total);
        } else {
          loadMoreBtn.hidden = false;
          if (observer !== null && scrollSentinel) {
            observer.unobserve(scrollSentinel);
            observer.observe(scrollSentinel);
          }
        }
      })
      .catch(function () {
        state.loading = false;
        state.hasError = true;
        listError.hidden = false;
        loadMoreBtn.hidden = true;
      });
  }

  function buildBackLink() {
    var backLink = document.createElement("a");
    backLink.className = "detail-back";
    backLink.setAttribute("href", "/");
    backLink.textContent = "Back to catalogue";
    backLink.addEventListener("click", function (event) {
      if (!isPlainLeftClick(event)) {
        return;
      }
      event.preventDefault();
      navigateToCatalogue();
    });
    return backLink;
  }

  function renderDetailMessage(headingText, bodyText) {
    detailView.replaceChildren();
    detailView.appendChild(buildBackLink());
    var box = document.createElement("article");
    box.className = "detail-card";
    var h = document.createElement("h1");
    h.className = "detail-title";
    h.textContent = headingText;
    box.appendChild(h);
    var p = document.createElement("p");
    p.className = "detail-message";
    p.textContent = bodyText;
    box.appendChild(p);
    detailView.appendChild(box);
  }

  function showDetail(productId) {
    catalogueView.hidden = true;
    detailView.hidden = false;
    state.detailSeq += 1;
    var reqSeq = state.detailSeq;

    renderDetailMessage("Loading product...", "Fetching latest catalogue entry.");

    var url = "/api/products/" + encodeURIComponent(productId);
    if (state.marketDay !== null) {
      url += "?day=" + encodeURIComponent(String(state.marketDay));
    }

    fetch(url, { headers: { Accept: "application/json" } })
      .then(function (response) {
        if (response.status === 404) {
          return null;
        }
        if (!response.ok) {
          throw new Error("API status " + String(response.status));
        }
        return response.json();
      })
      .then(function (item) {
        if (reqSeq !== state.detailSeq) {
          return;
        }
        if (item === null) {
          renderDetailMessage("Product not found", "This product is not listed for the selected day.");
          return;
        }
        detailView.replaceChildren();
        detailView.appendChild(buildBackLink());

        var card = document.createElement("article");
        card.className = "detail-card";
        card.setAttribute("data-product-id", item.id);

        var idEl = document.createElement("p");
        idEl.className = "detail-id";
        idEl.textContent = "SKU: " + item.id;
        card.appendChild(idEl);

        var titleEl = document.createElement("h1");
        titleEl.className = "detail-title";
        titleEl.textContent = item.title;
        card.appendChild(titleEl);

        var brandEl = document.createElement("p");
        brandEl.className = "detail-brand";
        brandEl.textContent = item.brand;
        card.appendChild(brandEl);

        if (typeof item.price_minor === "number") {
          var priceEl = document.createElement("p");
          priceEl.className = "detail-price";
          priceEl.textContent = formatPrice(item.price_minor, item.currency);
          card.appendChild(priceEl);
        }

        var stockEl = document.createElement("p");
        stockEl.className = "detail-stock stock-" + String(item.stock);
        stockEl.textContent = formatStock(item.stock, item.stock_qty);
        card.appendChild(stockEl);

        detailView.appendChild(card);
      })
      .catch(function () {
        if (reqSeq !== state.detailSeq) {
          return;
        }
        renderDetailMessage("Unable to load product", "Please try again.");
      });
  }

  function showCatalogue() {
    detailView.hidden = true;
    catalogueView.hidden = false;
    if (!state.started) {
      loadNextPage();
    }
  }

  function navigateToDetail(productId, url) {
    if (window.history && typeof window.history.pushState === "function") {
      window.history.pushState({ productId: productId }, "", url);
    }
    showDetail(productId);
  }

  function navigateToCatalogue() {
    if (window.history && typeof window.history.pushState === "function") {
      window.history.pushState({}, "", "/");
    }
    showCatalogue();
  }

  function routeCurrentPath() {
    var match = PRODUCT_PATH_RE.exec(window.location.pathname);
    if (match) {
      showDetail(match[1]);
    } else {
      showCatalogue();
    }
  }

  if (loadMoreBtn) {
    loadMoreBtn.addEventListener("click", function () {
      loadNextPage();
    });
  }

  if (listRetryBtn) {
    listRetryBtn.addEventListener("click", function () {
      loadNextPage();
    });
  }

  if (homeLink) {
    homeLink.addEventListener("click", function (event) {
      if (!isPlainLeftClick(event)) {
        return;
      }
      event.preventDefault();
      navigateToCatalogue();
    });
  }

  if (typeof window.IntersectionObserver === "function" && scrollSentinel) {
    observer = new window.IntersectionObserver(
      function (entries) {
        if (catalogueView.hidden || state.loading || state.done || state.hasError) {
          return;
        }
        for (var i = 0; i < entries.length; i += 1) {
          if (entries[i].isIntersecting) {
            loadNextPage();
            break;
          }
        }
      },
      { rootMargin: "200px 0px" }
    );
    observer.observe(scrollSentinel);
  }

  window.addEventListener("popstate", function () {
    routeCurrentPath();
  });

  routeCurrentPath();
})();
