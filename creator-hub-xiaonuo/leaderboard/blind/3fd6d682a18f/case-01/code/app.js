/* ==========================================================================
   林澈 · 个人顾问主页与选型排期工作台前端逻辑 (app.js)
   分层：
     1. ApiClient —— 独立通道 AbortController + 代际序号锁，防止慢响应倒灌
     2. WorkbenchStore —— 跨模块状态、localStorage 持久化、Undo/Redo 历史栈
     3. Catalog & Search —— 拼音输入法保护、清空按钮、空状态恢复与建议词
     4. Detail & Router —— URL Hash 路由、列表滚动位置恢复、目录滚动高亮
     5. CompareView —— 双向焦点锁弹窗、原生 SVG 四维雷达图（零文字重叠）
     6. Planner —— 14 周忙闲校验、连续空闲周智能顺延、非破坏方案带入
     7. ContactForm —— 实时单字段消错、防连点提交锁、503 重试与瞬时复制反馈
   ========================================================================== */
(function initLincheWorkbench(global) {
  "use strict";

  var STORAGE_KEY = "linche_workbench_v1";
  var MAX_COMPARE = 3;
  var MAX_HISTORY = 40;

  // =========================================================================
  // 1. 异步接口与请求时序控制层
  // =========================================================================
  var ApiClient = (function () {
    var controllers = {
      query: null,
      detail: null,
      plan: null
    };
    var seqs = {
      query: 0,
      detail: 0,
      plan: 0
    };

    function callWithChannel(channel, apiMethod, params) {
      if (!global.LincheMockAPI || typeof global.LincheMockAPI[apiMethod] !== "function") {
        return Promise.reject(new Error("未找到本地模拟接口 window.LincheMockAPI." + apiMethod));
      }
      if (controllers[channel]) {
        try {
          controllers[channel].abort();
        } catch (e) {}
      }
      var ctrl = typeof AbortController !== "undefined" ? new AbortController() : null;
      controllers[channel] = ctrl;
      seqs[channel] += 1;
      var mySeq = seqs[channel];

      return global.LincheMockAPI[apiMethod](params, ctrl ? { signal: ctrl.signal } : undefined).then(
        function (res) {
          if (mySeq !== seqs[channel] || (ctrl && ctrl.signal.aborted)) {
            var staleErr = new Error("STALE_RESPONSE");
            staleErr.isStale = true;
            throw staleErr;
          }
          return res;
        },
        function (err) {
          if (
            (err && err.name === "AbortError") ||
            mySeq !== seqs[channel] ||
            (ctrl && ctrl.signal.aborted)
          ) {
            var abortedErr = new Error("ABORTED");
            abortedErr.isStale = true;
            throw abortedErr;
          }
          throw err;
        }
      );
    }

    return {
      getBootstrap: function () {
        return global.LincheMockAPI.getBootstrap();
      },
      queryCatalog: function (params) {
        return callWithChannel("query", "queryCatalog", params);
      },
      getDetail: function (params) {
        return callWithChannel("detail", "getDetail", params);
      },
      evaluatePlan: function (params) {
        return callWithChannel("plan", "evaluatePlan", params);
      },
      submitInquiry: function (payload) {
        return global.LincheMockAPI.submitInquiry(payload);
      }
    };
  })();

  // =========================================================================
  // 2. 运行时状态与跨模块撤销/重做历史栈
  // =========================================================================
  var bootstrapData = null;
  var projectCache = {}; // id -> ProjectSummary
  var lastQueryResult = { projects: [], articles: [] };
  var lastPlanResult = null;
  var savedListScrollY = 0;
  var currentRoute = { view: "list", type: null, id: null };
  var isComposing = false;
  var isSubmitting = false;
  var lastCompareTrigger = null;

  var state = {
    theme: "light",
    query: "",
    category: "all",
    sortBy: "featured",
    favoritesOnly: false,
    favorites: [],
    comparedIds: [],
    plan: {
      modeId: "sprint",
      addonIds: [],
      scaleId: "team",
      startWeek: "2026-W47"
    },
    contactDraft: {
      name: "",
      email: "",
      message: ""
    }
  };

  var undoStack = [];
  var redoStack = [];

  function cloneSnapshot() {
    return {
      favorites: state.favorites.slice(),
      comparedIds: state.comparedIds.slice(),
      plan: {
        modeId: state.plan.modeId,
        addonIds: state.plan.addonIds.slice(),
        scaleId: state.plan.scaleId,
        startWeek: state.plan.startWeek
      }
    };
  }

  function snapshotsEqual(a, b) {
    return JSON.stringify(a) === JSON.stringify(b);
  }

  function applySnapshot(snap) {
    state.favorites = snap.favorites.slice();
    state.comparedIds = snap.comparedIds.slice();
    state.plan = {
      modeId: snap.plan.modeId,
      addonIds: snap.plan.addonIds.slice(),
      scaleId: snap.plan.scaleId,
      startWeek: snap.plan.startWeek
    };
    persistState();
    renderAllAfterStateMutation();
  }

  function commitWorkbenchMutation(mutatorFn) {
    var before = cloneSnapshot();
    mutatorFn();
    var after = cloneSnapshot();
    if (snapshotsEqual(before, after)) {
      return false;
    }
    undoStack.push(before);
    if (undoStack.length > MAX_HISTORY) {
      undoStack.shift();
    }
    redoStack.length = 0;
    persistState();
    updateUndoRedoButtons();
    return true;
  }

  function performUndo() {
    if (undoStack.length === 0) return;
    var current = cloneSnapshot();
    var prev = undoStack.pop();
    redoStack.push(current);
    applySnapshot(prev);
    showToast("已撤销上一步工作台操作");
  }

  function performRedo() {
    if (redoStack.length === 0) return;
    var current = cloneSnapshot();
    var next = redoStack.pop();
    undoStack.push(current);
    applySnapshot(next);
    showToast("已重做工作台操作");
  }

  function persistState() {
    try {
      localStorage.setItem(
        STORAGE_KEY,
        JSON.stringify({
          theme: state.theme,
          favorites: state.favorites,
          comparedIds: state.comparedIds,
          plan: state.plan,
          contactDraft: state.contactDraft
        })
      );
    } catch (e) {}
  }

  function loadPersistedState() {
    try {
      var raw = localStorage.getItem(STORAGE_KEY);
      if (!raw) return;
      var saved = JSON.parse(raw);
      if (!saved || typeof saved !== "object") return;
      if (saved.theme === "dark" || saved.theme === "light") state.theme = saved.theme;
      if (Array.isArray(saved.favorites)) state.favorites = saved.favorites.slice();
      if (Array.isArray(saved.comparedIds)) state.comparedIds = saved.comparedIds.slice(0, MAX_COMPARE);
      if (saved.plan && typeof saved.plan === "object") {
        if (typeof saved.plan.modeId === "string") state.plan.modeId = saved.plan.modeId;
        if (Array.isArray(saved.plan.addonIds)) state.plan.addonIds = saved.plan.addonIds.slice();
        if (typeof saved.plan.scaleId === "string") state.plan.scaleId = saved.plan.scaleId;
        if (typeof saved.plan.startWeek === "string") state.plan.startWeek = saved.plan.startWeek;
      }
      if (saved.contactDraft && typeof saved.contactDraft === "object") {
        state.contactDraft.name = typeof saved.contactDraft.name === "string" ? saved.contactDraft.name : "";
        state.contactDraft.email = typeof saved.contactDraft.email === "string" ? saved.contactDraft.email : "";
        state.contactDraft.message = typeof saved.contactDraft.message === "string" ? saved.contactDraft.message : "";
      }
    } catch (e) {}
  }

  // =========================================================================
  // 3. DOM 工具与轻量 Toast
  // =========================================================================
  function $(id) {
    return document.getElementById(id);
  }

  function escapeHtml(str) {
    return String(str == null ? "" : str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  var toastTimer = null;
  function showToast(msg) {
    var el = $("app-toast");
    if (!el) return;
    el.textContent = msg;
    el.hidden = false;
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(function () {
      el.hidden = true;
    }, 2400);
  }

  function applyTheme(theme) {
    state.theme = theme === "dark" ? "dark" : "light";
    document.documentElement.setAttribute("data-theme", state.theme);
    var labelEl = $("theme-label");
    var iconEl = $("theme-icon");
    if (labelEl) labelEl.textContent = state.theme === "dark" ? "浅色" : "深色";
    if (iconEl) iconEl.textContent = state.theme === "dark" ? "☀" : "◐";
    persistState();
  }

  function updateUndoRedoButtons() {
    var undoBtn = $("btn-undo");
    var redoBtn = $("btn-redo");
    if (undoBtn) undoBtn.disabled = undoStack.length === 0;
    if (redoBtn) redoBtn.disabled = redoStack.length === 0;
  }

  // =========================================================================
  // 4. 列表查询、渲染与空状态引导
  // =========================================================================
  function triggerCatalogQuery() {
    var resultsWrap = $("catalog-results");
    var statusEl = $("catalog-status");
    if (resultsWrap) resultsWrap.classList.add("is-loading");
    if (statusEl) statusEl.textContent = "正在更新检索结果…";

    return ApiClient.queryCatalog({
      query: state.query,
      category: state.category,
      sortBy: state.sortBy,
      favoritesOnly: state.favoritesOnly,
      favoriteIds: state.favorites
    })
      .then(function (res) {
        lastQueryResult = res;
        res.projects.forEach(function (p) {
          projectCache[p.id] = p;
        });
        renderCatalog(res);
        if (resultsWrap) resultsWrap.classList.remove("is-loading");
        if (statusEl) {
          statusEl.textContent =
            "共 " + res.projects.length + " 份项目方案 · " + res.articles.length + " 篇实测手记";
        }
      })
      .catch(function (err) {
        if (err && err.isStale) return;
        if (resultsWrap) resultsWrap.classList.remove("is-loading");
        if (statusEl) statusEl.textContent = "检索加载失败，请重试";
      });
  }

  function renderCategoryOptions() {
    var container = $("category-filter");
    if (!container || !bootstrapData) return;
    container.innerHTML = bootstrapData.categories
      .map(function (cat) {
        var active = state.category === cat.id;
        return (
          '<button type="button" class="cat-btn" data-testid="category-option" data-category="' +
          escapeHtml(cat.id) +
          '" aria-pressed="' +
          String(active) +
          '" data-active="' +
          String(active) +
          '">' +
          escapeHtml(cat.label) +
          "</button>"
        );
      })
      .join("");
  }

  function renderSortOptions() {
    var sel = $("sort-control");
    if (!sel || !bootstrapData) return;
    sel.innerHTML = bootstrapData.sortOptions
      .map(function (opt) {
        return '<option value="' + escapeHtml(opt.id) + '">' + escapeHtml(opt.label) + "</option>";
      })
      .join("");
    sel.value = state.sortBy;
  }

  function renderFavoriteFilterButton() {
    var btn = $("favorite-filter-btn");
    var badge = $("favorite-count-badge");
    if (btn) {
      btn.setAttribute("aria-pressed", String(state.favoritesOnly));
      btn.setAttribute("data-active", String(state.favoritesOnly));
    }
    if (badge) {
      badge.textContent = String(state.favorites.length);
    }
  }

  function renderCatalog(res) {
    var emptyEl = $("empty-state");
    var resultsEl = $("catalog-results");
    var projBlock = $("projects-block");
    var artBlock = $("articles-block");
    var projList = $("project-list");
    var artList = $("article-list");
    var projCount = $("projects-count");
    var artCount = $("articles-count");

    var totalCount = res.projects.length + res.articles.length;
    if (totalCount === 0) {
      if (emptyEl) emptyEl.hidden = false;
      if (resultsEl) resultsEl.hidden = true;
      var reasonEl = $("empty-reason");
      if (reasonEl) {
        if (state.favoritesOnly && state.favorites.length === 0) {
          reasonEl.textContent = "你开启了“只看已收藏”，但当前还没有收藏任何项目或手记。";
        } else if (state.query.trim()) {
          reasonEl.textContent =
            "未找到与“" + state.query.trim() + "”同时匹配的内容，可尝试减少关键词或一键恢复全部列表。";
        } else {
          reasonEl.textContent = "当前筛选组合下暂无内容，点击下方按钮可一键重置所有条件。";
        }
      }
      return;
    }

    if (emptyEl) emptyEl.hidden = true;
    if (resultsEl) resultsEl.hidden = false;

    if (projCount) projCount.textContent = String(res.projects.length);
    if (artCount) artCount.textContent = String(res.articles.length);

    if (projBlock) projBlock.hidden = res.projects.length === 0;
    if (artBlock) artBlock.hidden = res.articles.length === 0;

    if (projList) {
      projList.innerHTML = res.projects
        .map(function (p) {
          var isFav = state.favorites.indexOf(p.id) !== -1;
          var isCmp = state.comparedIds.indexOf(p.id) !== -1;
          return (
            '<article class="card" data-testid="project-card" data-id="' +
            escapeHtml(p.id) +
            '">' +
            '<div class="card-meta">' +
            '<span class="cat-tag">' +
            escapeHtml(p.categoryLabel) +
            "</span>" +
            "<span>" +
            escapeHtml(p.date) +
            " · " +
            escapeHtml(p.durationHint) +
            " · 复杂度 " +
            escapeHtml(p.depthScore) +
            "</span>" +
            "</div>" +
            '<h4 class="card-title">' +
            escapeHtml(p.title) +
            "</h4>" +
            '<p class="card-summary">' +
            escapeHtml(p.summary) +
            "</p>" +
            '<div class="tag-row">' +
            p.tags
              .map(function (t) {
                return '<span class="tag-pill">' + escapeHtml(t) + "</span>";
              })
              .join("") +
            "</div>" +
            '<div class="card-actions">' +
            '<button type="button" class="btn btn-outline btn-sm" data-testid="project-open" data-action="open-project" data-id="' +
            escapeHtml(p.id) +
            '">查看方案详情</button>' +
            '<div class="card-action-group">' +
            '<button type="button" class="icon-toggle-btn" data-testid="favorite-btn" data-action="toggle-fav" data-id="' +
            escapeHtml(p.id) +
            '" aria-pressed="' +
            String(isFav) +
            '" data-favorited="' +
            String(isFav) +
            '">' +
            (isFav ? "★ 已收藏" : "☆ 收藏") +
            "</button>" +
            '<button type="button" class="icon-toggle-btn" data-testid="compare-toggle" data-action="toggle-compare" data-id="' +
            escapeHtml(p.id) +
            '" aria-pressed="' +
            String(isCmp) +
            '" data-compared="' +
            String(isCmp) +
            '">' +
            (isCmp ? "✓ 已选对比" : "+ 对比") +
            "</button>" +
            "</div>" +
            "</div>" +
            "</article>"
          );
        })
        .join("");
    }

    if (artList) {
      artList.innerHTML = res.articles
        .map(function (a) {
          var isFav = state.favorites.indexOf(a.id) !== -1;
          var catLabel =
            (bootstrapData &&
              bootstrapData.categories.find(function (c) {
                return c.id === a.category;
              })?.label) ||
            a.category;
          return (
            '<article class="card" data-testid="article-card" data-id="' +
            escapeHtml(a.id) +
            '">' +
            '<div class="card-meta">' +
            '<span class="cat-tag">' +
            escapeHtml(catLabel) +
            "</span>" +
            "<span>" +
            escapeHtml(a.date) +
            " · 约 " +
            escapeHtml(a.readingMinutes) +
            " 分钟 · " +
            escapeHtml(a.tocCount) +
            " 节</span>" +
            "</div>" +
            '<h4 class="card-title">' +
            escapeHtml(a.title) +
            "</h4>" +
            '<p class="card-summary">' +
            escapeHtml(a.summary) +
            "</p>" +
            '<div class="tag-row">' +
            a.tags
              .map(function (t) {
                return '<span class="tag-pill">' + escapeHtml(t) + "</span>";
              })
              .join("") +
            "</div>" +
            '<div class="card-actions">' +
            '<button type="button" class="btn btn-outline btn-sm" data-testid="article-open" data-action="open-article" data-id="' +
            escapeHtml(a.id) +
            '">阅读完整手记</button>' +
            '<button type="button" class="icon-toggle-btn" data-testid="favorite-btn" data-action="toggle-fav" data-id="' +
            escapeHtml(a.id) +
            '" aria-pressed="' +
            String(isFav) +
            '" data-favorited="' +
            String(isFav) +
            '">' +
            (isFav ? "★ 已收藏" : "☆ 收藏") +
            "</button>" +
            "</div>" +
            "</article>"
          );
        })
        .join("");
    }
  }

  // =========================================================================
  // 5. 详情视图、Hash 路由与滚动位置恢复
  // =========================================================================
  function parseHashRoute() {
    var h = (global.location.hash || "").replace(/^#/, "");
    var m = /^detail\/(project|article)\/([^/?#]+)$/.exec(h);
    if (m) {
      return { view: "detail", type: m[1], id: decodeURIComponent(m[2]) };
    }
    return { view: "list", type: null, id: null };
  }

  function openDetail(type, id, pushHash) {
    if (currentRoute.view === "list") {
      savedListScrollY = global.scrollY || global.pageYOffset || 0;
    }
    currentRoute = { view: "detail", type: type, id: id };
    if (pushHash) {
      var targetHash = "#detail/" + type + "/" + encodeURIComponent(id);
      if (global.location.hash !== targetHash) {
        global.location.hash = targetHash;
      }
    }

    var catalogSec = $("catalog-section");
    var detailView = $("detail-view");
    var loadingEl = $("detail-loading");
    var errorEl = $("detail-error");
    var layoutEl = $("detail-layout");
    if (catalogSec) catalogSec.hidden = true;
    if (detailView) detailView.hidden = false;
    if (errorEl) errorEl.hidden = true;
    if (loadingEl) loadingEl.hidden = false;

    global.scrollTo({ top: 0, behavior: "instant" });

    ApiClient.getDetail({ type: type, id: id })
      .then(function (res) {
        if (loadingEl) loadingEl.hidden = true;
        if (layoutEl) layoutEl.hidden = false;
        renderDetailContent(res);
      })
      .catch(function (err) {
        if (err && err.isStale) return;
        if (loadingEl) loadingEl.hidden = true;
        if (errorEl) {
          errorEl.textContent = (err && err.message) || "加载详情失败，请返回列表重试。";
          errorEl.hidden = false;
        }
      });
  }

  function closeDetailToList(updateHash) {
    currentRoute = { view: "list", type: null, id: null };
    if (updateHash && /^#detail\//.test(global.location.hash)) {
      if (global.history && typeof global.history.pushState === "function") {
        global.history.pushState(null, "", global.location.pathname + global.location.search);
      } else {
        global.location.hash = "";
      }
    }
    var catalogSec = $("catalog-section");
    var detailView = $("detail-view");
    if (detailView) detailView.hidden = true;
    if (catalogSec) catalogSec.hidden = false;

    var y = savedListScrollY;
    requestAnimationFrame(function () {
      global.scrollTo({ top: y, behavior: "instant" });
    });
  }

  function wrapTablesInHtml(html) {
    var tmp = document.createElement("div");
    tmp.innerHTML = html;
    var tables = tmp.querySelectorAll("table");
    for (var i = 0; i < tables.length; i++) {
      var tbl = tables[i];
      if (tbl.parentElement && tbl.parentElement.classList.contains("table-wrap")) continue;
      var wrap = document.createElement("div");
      wrap.className = "table-wrap";
      tbl.parentNode.insertBefore(wrap, tbl);
      wrap.appendChild(tbl);
    }
    return tmp.innerHTML;
  }

  function renderDetailContent(res) {
    var metaEl = $("detail-meta");
    var titleEl = $("detail-title");
    var summaryEl = $("detail-summary");
    var tagsEl = $("detail-tags");
    var bodyEl = $("detail-body");
    var sidebarEl = $("detail-sidebar");
    var layoutEl = $("detail-layout");
    var tocList = $("toc-list");
    var prevBtn = $("article-prev");
    var nextBtn = $("article-next");
    var footerEl = $("detail-footer");

    if (res.type === "article") {
      var art = res.item;
      if (metaEl) {
        metaEl.innerHTML =
          "<span>实测手记</span><span>·</span><span>" +
          escapeHtml(art.date) +
          "</span><span>·</span><span>约 " +
          escapeHtml(art.readingMinutes) +
          " 分钟阅读</span>";
      }
      if (titleEl) titleEl.textContent = art.title;
      if (summaryEl) summaryEl.textContent = art.summary;
      if (tagsEl) {
        tagsEl.innerHTML = art.tags
          .map(function (t) {
            return '<span class="tag-pill">' + escapeHtml(t) + "</span>";
          })
          .join("");
      }
      if (bodyEl) {
        bodyEl.innerHTML = wrapTablesInHtml(art.bodyHtml || "");
      }
      if (layoutEl) layoutEl.classList.remove("no-toc");
      if (sidebarEl) sidebarEl.hidden = false;
      if (tocList) {
        tocList.innerHTML = (art.toc || [])
          .map(function (entry, idx) {
            return (
              '<li><a class="toc-link level-' +
              escapeHtml(entry.level || 2) +
              (idx === 0 ? " is-active" : "") +
              '" href="#' +
              escapeHtml(entry.id) +
              '" data-toc-target="' +
              escapeHtml(entry.id) +
              '">' +
              escapeHtml(entry.title) +
              "</a></li>"
            );
          })
          .join("");
      }

      if (prevBtn && art.prevArticle) {
        prevBtn.hidden = false;
        prevBtn.dataset.targetId = art.prevArticle.id;
        prevBtn.title = "上一篇：" + art.prevArticle.title;
      }
      if (nextBtn && art.nextArticle) {
        nextBtn.hidden = false;
        nextBtn.dataset.targetId = art.nextArticle.id;
        nextBtn.title = "下一篇：" + art.nextArticle.title;
      }
      if (footerEl) {
        footerEl.innerHTML =
          '<button type="button" class="btn btn-outline btn-sm" data-nav-article="' +
          escapeHtml(art.prevArticle.id) +
          '">← 上一篇：' +
          escapeHtml(art.prevArticle.title) +
          "</button>" +
          '<button type="button" class="btn btn-outline btn-sm" data-nav-article="' +
          escapeHtml(art.nextArticle.id) +
          '">下一篇：' +
          escapeHtml(art.nextArticle.title) +
          " →</button>";
      }
      updateActiveTocOnScroll();
    } else {
      var proj = res.item;
      if (metaEl) {
        metaEl.innerHTML =
          '<span class="cat-tag">' +
          escapeHtml(proj.categoryLabel) +
          "</span><span>" +
          escapeHtml(proj.date) +
          "</span><span>·</span><span>" +
          escapeHtml(proj.durationHint) +
          "</span><span>·</span><span>工程复杂度 " +
          escapeHtml(proj.depthScore) +
          "</span>";
      }
      if (titleEl) titleEl.textContent = proj.title;
      if (summaryEl) summaryEl.textContent = proj.summary;
      if (tagsEl) {
        tagsEl.innerHTML = proj.tags
          .map(function (t) {
            return '<span class="tag-pill">' + escapeHtml(t) + "</span>";
          })
          .join("");
      }
      if (layoutEl) layoutEl.classList.add("no-toc");
      if (sidebarEl) sidebarEl.hidden = true;
      if (prevBtn) prevBtn.hidden = true;
      if (nextBtn) nextBtn.hidden = true;

      if (bodyEl) {
        var html =
          "<h2>适用业务场景</h2><p>" +
          escapeHtml(proj.scenario) +
          "</p><h2>核心交付物清单</h2><ul>" +
          proj.deliverables
            .map(function (d) {
              return "<li>" + escapeHtml(d) + "</li>";
            })
            .join("") +
          "</ul><h2>工程实现与架构要点</h2>" +
          (proj.detailParagraphs || [])
            .map(function (p) {
              return "<p>" + escapeHtml(p) + "</p>";
            })
            .join("") +
          "<blockquote><strong>架构摘要：</strong>" +
          escapeHtml(proj.architectureNotes) +
          "</blockquote>";
        bodyEl.innerHTML = html;
      }
      if (footerEl) {
        var isCmp = state.comparedIds.indexOf(proj.id) !== -1;
        footerEl.innerHTML =
          '<button type="button" class="btn btn-primary btn-sm" data-action="toggle-compare" data-id="' +
          escapeHtml(proj.id) +
          '">' +
          (isCmp ? "✓ 已加入对比篮" : "+ 加入横向对比篮") +
          "</button>";
      }
    }
  }

  function updateActiveTocOnScroll() {
    if (currentRoute.view !== "detail" || currentRoute.type !== "article") return;
    var tocLinks = document.querySelectorAll("#toc-list .toc-link");
    if (!tocLinks.length) return;
    var activeId = tocLinks[0].getAttribute("data-toc-target");
    var threshold = 130;
    for (var i = 0; i < tocLinks.length; i++) {
      var targetId = tocLinks[i].getAttribute("data-toc-target");
      var heading = document.getElementById(targetId);
      if (heading) {
        var rect = heading.getBoundingClientRect();
        if (rect.top <= threshold) {
          activeId = targetId;
        }
      }
    }
    for (var j = 0; j < tocLinks.length; j++) {
      var link = tocLinks[j];
      if (link.getAttribute("data-toc-target") === activeId) {
        link.classList.add("is-active");
      } else {
        link.classList.remove("is-active");
      }
    }
  }

  // =========================================================================
  // 6. 横向对比栏、原生 SVG 四维雷达图与双向焦点锁弹窗
  // =========================================================================
  function getComparedProjects() {
    return state.comparedIds
      .map(function (id) {
        return projectCache[id];
      })
      .filter(Boolean);
  }

  function renderCompareBar() {
    var bar = $("compare-bar");
    var itemsEl = $("compare-bar-items");
    var countEl = $("compare-count");
    var list = getComparedProjects();
    if (!bar || !itemsEl) return;
    if (list.length === 0) {
      bar.hidden = true;
      return;
    }
    bar.hidden = false;
    if (countEl) countEl.textContent = String(list.length);
    itemsEl.innerHTML = list
      .map(function (p) {
        return (
          '<span class="compare-chip">' +
          escapeHtml(p.title.slice(0, 12)) +
          (p.title.length > 12 ? "…" : "") +
          '<button type="button" data-action="remove-compare" data-id="' +
          escapeHtml(p.id) +
          '" aria-label="移除对比项目 ' +
          escapeHtml(p.title) +
          '">×</button></span>'
        );
      })
      .join("");
  }

  function renderCompareSvgChart(projects) {
    var svg = $("compare-chart");
    if (!svg) return;
    if (!projects.length) {
      svg.innerHTML = "";
      return;
    }

    var axes = projects[0].radarAxes || ["回归覆盖度", "接入轻量度", "排障可解释性", "交付敏捷度"];
    var cx = 240;
    var cy = 150;
    var maxR = 86;
    var palette = ["#1d4e6b", "#d97706", "#059669"];
    if (state.theme === "dark") {
      palette = ["#5cb8e4", "#fbbf24", "#34d399"];
    }

    var parts = [];
    // 同心菱形网格（25, 50, 75, 100）
    [0.25, 0.5, 0.75, 1].forEach(function (ratio) {
      var r = maxR * ratio;
      var pts = [
        cx + "," + (cy - r),
        cx + r + "," + cy,
        cx + "," + (cy + r),
        cx - r + "," + cy
      ].join(" ");
      parts.push(
        '<polygon points="' +
          pts +
          '" fill="none" stroke="var(--border-strong)" stroke-opacity="0.55" stroke-width="1"/>'
      );
    });

    // 十字轴线
    parts.push(
      '<line x1="' + cx + '" y1="' + (cy - maxR) + '" x2="' + cx + '" y2="' + (cy + maxR) + '" stroke="var(--border-strong)" stroke-width="1"/>'
    );
    parts.push(
      '<line x1="' + (cx - maxR) + '" y1="' + cy + '" x2="' + (cx + maxR) + '" y2="' + cy + '" stroke="var(--border-strong)" stroke-width="1"/>'
    );

    // 4 个轴标签（严格外延留白，保证零重叠）
    var labelSpecs = [
      { x: cx, y: cy - maxR - 18, anchor: "middle" },
      { x: cx + maxR + 14, y: cy + 4, anchor: "start" },
      { x: cx, y: cy + maxR + 24, anchor: "middle" },
      { x: cx - maxR - 14, y: cy + 4, anchor: "end" }
    ];
    axes.slice(0, 4).forEach(function (axisName, idx) {
      var spec = labelSpecs[idx];
      parts.push(
        '<text x="' +
          spec.x +
          '" y="' +
          spec.y +
          '" text-anchor="' +
          spec.anchor +
          '" fill="var(--text-primary)" font-size="12.5" font-weight="700">' +
          escapeHtml(axisName) +
          "</text>"
      );
    });

    // 各项目多边形与顶点
    projects.forEach(function (proj, pIdx) {
      var color = palette[pIdx % palette.length];
      var coords = axes.slice(0, 4).map(function (axisName, aIdx) {
        var score = Number((proj.metrics && proj.metrics[axisName]) || 0);
        var r = (Math.max(0, Math.min(100, score)) / 100) * maxR;
        if (aIdx === 0) return [cx, cy - r];
        if (aIdx === 1) return [cx + r, cy];
        if (aIdx === 2) return [cx, cy + r];
        return [cx - r, cy];
      });
      var polyStr = coords
        .map(function (pt) {
          return pt[0].toFixed(1) + "," + pt[1].toFixed(1);
        })
        .join(" ");
      parts.push(
        '<polygon points="' +
          polyStr +
          '" fill="' +
          color +
          '" fill-opacity="0.18" stroke="' +
          color +
          '" stroke-width="2.2"/>'
      );
      coords.forEach(function (pt) {
        parts.push('<circle cx="' + pt[0].toFixed(1) + '" cy="' + pt[1].toFixed(1) + '" r="3.6" fill="' + color + '"/>');
      });
    });

    // 底部图例（居中分布，每项最多 10 字防重叠）
    var legendY = 304;
    var count = projects.length;
    var spacing = 152;
    var startX = cx - ((count - 1) * spacing) / 2;
    projects.forEach(function (proj, pIdx) {
      var color = palette[pIdx % palette.length];
      var lx = startX + pIdx * spacing;
      var shortTitle = proj.title.length > 9 ? proj.title.slice(0, 9) + "…" : proj.title;
      parts.push('<circle cx="' + (lx - 48) + '" cy="' + (legendY - 4) + '" r="5" fill="' + color + '"/>');
      parts.push(
        '<text x="' +
          (lx - 38) +
          '" y="' +
          legendY +
          '" fill="var(--text-secondary)" font-size="11.5" font-weight="600">' +
          escapeHtml(shortTitle) +
          "</text>"
      );
    });

    svg.innerHTML = parts.join("");
  }

  function renderCompareTable(projects) {
    var table = $("compare-table");
    if (!table) return;
    if (!projects.length) {
      table.innerHTML = "";
      return;
    }
    var head =
      "<thead><tr><th>对比维度</th>" +
      projects
        .map(function (p) {
          return "<th>" + escapeHtml(p.title) + "</th>";
        })
        .join("") +
      "</tr></thead>";

    var axes = projects[0].radarAxes || ["回归覆盖度", "接入轻量度", "排障可解释性", "交付敏捷度"];
    var rows = [
      {
        label: "业务方向",
        cells: projects.map(function (p) {
          return escapeHtml(p.categoryLabel);
        })
      },
      {
        label: "参考周期",
        cells: projects.map(function (p) {
          return escapeHtml(p.durationHint);
        })
      },
      {
        label: "工程复杂度",
        cells: projects.map(function (p) {
          return "<strong>" + escapeHtml(p.depthScore) + "</strong> / 100";
        })
      }
    ];

    axes.forEach(function (ax) {
      rows.push({
        label: ax,
        cells: projects.map(function (p) {
          return String((p.metrics && p.metrics[ax]) || "--") + " 分";
        })
      });
    });

    rows.push({
      label: "核心交付物",
      cells: projects.map(function (p) {
        return (
          "<ul>" +
          p.deliverables
            .map(function (d) {
              return "<li>" + escapeHtml(d) + "</li>";
            })
            .join("") +
          "</ul>"
        );
      })
    });

    var body =
      "<tbody>" +
      rows
        .map(function (r) {
          return (
            "<tr><th>" +
            escapeHtml(r.label) +
            "</th>" +
            r.cells
              .map(function (c) {
                return "<td>" + c + "</td>";
              })
              .join("") +
            "</tr>"
          );
        })
        .join("") +
      "</tbody>";

    table.innerHTML = head + body;
  }

  function openComparePanel(triggerEl) {
    var projects = getComparedProjects();
    if (!projects.length) return;
    lastCompareTrigger = triggerEl || document.activeElement;
    renderCompareSvgChart(projects);
    renderCompareTable(projects);
    var backdrop = $("compare-backdrop");
    if (backdrop) backdrop.hidden = false;
    var closeBtn = $("compare-close");
    if (closeBtn) closeBtn.focus();
  }

  function closeComparePanel() {
    var backdrop = $("compare-backdrop");
    if (!backdrop || backdrop.hidden) return;
    backdrop.hidden = true;
    if (lastCompareTrigger && typeof lastCompareTrigger.focus === "function" && document.contains(lastCompareTrigger)) {
      lastCompareTrigger.focus();
    } else {
      var openBtn = $("compare-open");
      if (openBtn && !openBtn.hidden) openBtn.focus();
    }
  }

  function handleModalFocusTrap(e) {
    var backdrop = $("compare-backdrop");
    if (!backdrop || backdrop.hidden) return;
    if (e.key === "Escape") {
      e.preventDefault();
      closeComparePanel();
      return;
    }
    if (e.key !== "Tab") return;
    var panel = $("compare-panel");
    var focusables = panel.querySelectorAll(
      'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'
    );
    if (!focusables.length) return;
    var first = focusables[0];
    var last = focusables[focusables.length - 1];
    if (e.shiftKey && document.activeElement === first) {
      e.preventDefault();
      last.focus();
    } else if (!e.shiftKey && document.activeElement === last) {
      e.preventDefault();
      first.focus();
    }
  }

  // =========================================================================
  // 7. 排期与预算规划台 + 连续空闲周智能顺延 + 非破坏带入咨询单
  // =========================================================================
  function renderPlannerControls() {
    if (!bootstrapData || !bootstrapData.plannerCatalog) return;
    var cat = bootstrapData.plannerCatalog;

    var modeList = $("est-mode-list");
    if (modeList) {
      modeList.innerHTML = cat.modes
        .map(function (m) {
          var active = state.plan.modeId === m.id;
          return (
            '<button type="button" class="est-option-btn" data-testid="est-type" data-mode-id="' +
            escapeHtml(m.id) +
            '" aria-pressed="' +
            String(active) +
            '" aria-checked="' +
            String(active) +
            '" data-active="' +
            String(active) +
            '">' +
            '<span class="est-option-title">' +
            escapeHtml(m.label) +
            "</span>" +
            '<span class="est-option-sub">' +
            escapeHtml(m.baseWeeks) +
            " 周起 · ¥" +
            escapeHtml(m.baseMinK) +
            "k–" +
            escapeHtml(m.baseMaxK) +
            "k</span>" +
            "</button>"
          );
        })
        .join("");
    }

    var addonList = $("est-addon-list");
    if (addonList) {
      addonList.innerHTML = cat.addons
        .map(function (a) {
          var active = state.plan.addonIds.indexOf(a.id) !== -1;
          return (
            '<button type="button" class="est-option-btn" data-testid="est-addon" data-addon-id="' +
            escapeHtml(a.id) +
            '" aria-pressed="' +
            String(active) +
            '" data-active="' +
            String(active) +
            '">' +
            '<span class="est-option-title">' +
            (active ? "✓ " : "+ ") +
            escapeHtml(a.label) +
            "</span>" +
            '<span class="est-option-sub">+' +
            escapeHtml(a.addWeeks) +
            " 周 · +¥" +
            escapeHtml(a.addMinK) +
            "k–" +
            escapeHtml(a.addMaxK) +
            "k</span>" +
            "</button>"
          );
        })
        .join("");
    }

    var scaleSel = $("est-scale");
    if (scaleSel) {
      scaleSel.innerHTML = cat.scales
        .map(function (s) {
          return '<option value="' + escapeHtml(s.id) + '">' + escapeHtml(s.label) + "</option>";
        })
        .join("");
      scaleSel.value = state.plan.scaleId;
    }

    var weekGrid = $("est-start-week");
    if (weekGrid) {
      var selectableWeeks = cat.calendarWeeks.filter(function (w) {
        return w.selectableAsStart;
      });
      weekGrid.innerHTML = selectableWeeks
        .map(function (w) {
          var active = state.plan.startWeek === w.week;
          var shortLabel = w.week.replace("2026-", "");
          return (
            '<button type="button" class="week-btn' +
            (w.busy ? " is-busy-start" : "") +
            '" data-week="' +
            escapeHtml(w.week) +
            '" aria-pressed="' +
            String(active) +
            '" data-active="' +
            String(active) +
            '" title="' +
            escapeHtml(w.label + (w.busy ? "（" + w.busyReason + "）" : "（空闲）")) +
            '">' +
            '<span class="week-btn-label">' +
            escapeHtml(shortLabel) +
            "</span>" +
            '<span class="week-btn-state">' +
            (w.busy ? "繁忙" : "空闲") +
            "</span>" +
            "</button>"
          );
        })
        .join("");
    }
  }

  function findNearestFreeStartWeek(totalWeeks) {
    if (!bootstrapData || !bootstrapData.plannerCatalog) return null;
    var weeks = bootstrapData.plannerCatalog.calendarWeeks;
    for (var i = 0; i < weeks.length; i++) {
      if (!weeks[i].selectableAsStart) continue;
      if (i + totalWeeks > weeks.length) continue;
      var allFree = true;
      for (var j = 0; j < totalWeeks; j++) {
        if (weeks[i + j].busy) {
          allFree = false;
          break;
        }
      }
      if (allFree) {
        return weeks[i];
      }
    }
    return null;
  }

  function renderCalendarStrip(planRes) {
    var strip = $("calendar-strip");
    if (!strip || !bootstrapData || !bootstrapData.plannerCatalog) return;
    var weeks = bootstrapData.plannerCatalog.calendarWeeks;
    var startIdx = weeks.findIndex(function (w) {
      return w.week === state.plan.startWeek;
    });
    var span = planRes ? planRes.totalWeeks : 2;
    strip.innerHTML = weeks
      .map(function (w, idx) {
        var inRange = startIdx >= 0 && idx >= startIdx && idx < startIdx + span;
        var cls = "cal-cell" + (w.busy ? " is-busy" : "") + (inRange ? " is-in-range" : "");
        return (
          '<div class="' +
          cls +
          '" title="' +
          escapeHtml(w.label + (w.busy ? "：" + w.busyReason : "：空闲")) +
          '">' +
          "<div>" +
          escapeHtml(w.week.replace("2026-", "")) +
          "</div>" +
          "<div>" +
          (w.busy ? "占" : "闲") +
          "</div>" +
          "</div>"
        );
      })
      .join("");
  }

  function triggerPlanEvaluation() {
    var badge = $("est-sync-badge");
    if (badge) badge.textContent = "测算中…";

    return ApiClient.evaluatePlan({
      modeId: state.plan.modeId,
      addonIds: state.plan.addonIds,
      scaleId: state.plan.scaleId,
      startWeek: state.plan.startWeek
    })
      .then(function (res) {
        lastPlanResult = res;
        if (badge) badge.textContent = "已同步";
        renderPlanOutput(res);
        renderCalendarStrip(res);
        renderContactContextPreview();
      })
      .catch(function (err) {
        if (err && err.isStale) return;
        if (badge) badge.textContent = "测算异常";
      });
  }

  function renderPlanOutput(res) {
    var weeksEl = $("est-weeks-val");
    var budgetEl = $("est-budget-val");
    var windowEl = $("est-window-line");
    var conflictBox = $("est-conflict-box");
    var conflictMsg = $("est-conflict-msg");
    var conflictWeeks = $("est-conflict-weeks");
    var conflictActions = $("est-conflict-actions");
    var okBox = $("est-ok-box");
    var msList = $("est-milestones");

    if (weeksEl) weeksEl.textContent = res.totalWeeks + " 周";
    if (budgetEl) budgetEl.textContent = "¥" + res.budgetMinK + "k – " + res.budgetMaxK + "k";
    if (windowEl) {
      windowEl.textContent =
        "排期窗口：" + res.startWeekLabel + " → " + res.endWeekLabel + "（" + res.modeLabel + "）";
    }

    if (res.conflict && res.conflict.hasConflict) {
      if (conflictBox) conflictBox.hidden = false;
      if (okBox) okBox.hidden = true;
      if (conflictMsg) conflictMsg.textContent = res.conflict.message;
      if (conflictWeeks) {
        conflictWeeks.innerHTML = res.conflict.busyWeeks
          .map(function (bw) {
            return "<li>" + escapeHtml(bw.label) + "：" + escapeHtml(bw.reason) + "</li>";
          })
          .join("");
      }
      if (conflictActions) {
        var nearest = findNearestFreeStartWeek(res.totalWeeks);
        if (nearest) {
          conflictActions.innerHTML =
            '<button type="button" class="btn btn-primary btn-sm" id="btn-resolve-conflict" data-free-week="' +
            escapeHtml(nearest.week) +
            '">顺延至最近空闲档期（' +
            escapeHtml(nearest.week.replace("2026-", "")) +
            " 起）</button>";
        } else {
          conflictActions.innerHTML =
            '<span class="conflict-msg">当前 14 周窗口内暂无连续 ' +
            escapeHtml(res.totalWeeks) +
            " 周空闲，建议减少附加模块或重置配置后重试。</span>";
        }
      }
    } else {
      if (conflictBox) conflictBox.hidden = true;
      if (okBox) okBox.hidden = false;
    }

    if (msList) {
      msList.innerHTML = res.milestones
        .map(function (m) {
          return (
            '<li class="milestone-item">' +
            '<div class="milestone-head">' +
            "<span>" +
            escapeHtml(m.phase + " · " + m.title) +
            "</span>" +
            '<span class="milestone-week">' +
            escapeHtml(m.weekRangeLabel) +
            "</span>" +
            "</div>" +
            '<div class="milestone-desc">' +
            escapeHtml(m.deliverable) +
            "</div>" +
            "</li>"
          );
        })
        .join("");
    }
  }

  function renderContactContextPreview() {
    var el = $("contact-context-body");
    if (!el) return;
    var cmpList = getComparedProjects();
    var projPart =
      cmpList.length > 0
        ? "已选对比方案：" +
          cmpList
            .map(function (p) {
              return p.title;
            })
            .join("、")
        : "暂未勾选对比方案";
    var planPart = lastPlanResult
      ? "当前排期：" +
        lastPlanResult.modeLabel +
        "（" +
        lastPlanResult.totalWeeks +
        " 周，¥" +
        lastPlanResult.budgetMinK +
        "k–" +
        lastPlanResult.budgetMaxK +
        "k，" +
        lastPlanResult.startWeek +
        " 起）"
      : "";
    el.textContent = projPart + (planPart ? " ｜ " + planPart : "");
  }

  function applyWorkbenchToContact() {
    if (lastPlanResult && lastPlanResult.conflict && lastPlanResult.conflict.hasConflict) {
      showToast("当前排期存在繁忙周冲突，建议先点击“顺延至最近空闲档期”");
    }

    var cmpList = getComparedProjects();
    var lines = ["【工作台选型与排期摘要】"];
    if (cmpList.length > 0) {
      lines.push(
        "意向参考方案：" +
          cmpList
            .map(function (p) {
              return p.title;
            })
            .join("；")
      );
    } else {
      lines.push("意向参考方案：暂未指定（希望顾问协助选型）");
    }
    if (lastPlanResult) {
      lines.push(
        "合作配置：" +
          lastPlanResult.modeLabel +
          " / " +
          lastPlanResult.scaleLabel +
          (lastPlanResult.addonLabels.length ? " / 附加：" + lastPlanResult.addonLabels.join("、") : "")
      );
      lines.push(
        "排期与预算：" +
          lastPlanResult.startWeek +
          " 起，共 " +
          lastPlanResult.totalWeeks +
          " 周，参考预算 ¥" +
          lastPlanResult.budgetMinK +
          "k–" +
          lastPlanResult.budgetMaxK +
          "k"
      );
    }
    var summaryBlock = lines.join("\n");

    var msgEl = $("contact-message");
    if (!msgEl) return;
    var currentVal = msgEl.value || "";
    var marker = "【工作台选型与排期摘要】";
    var markerIdx = currentVal.indexOf(marker);
    var nextVal = "";
    if (markerIdx !== -1) {
      // 保留用户此前手写部分，仅替换工作台摘要区块
      var prefix = currentVal.slice(0, markerIdx).trimEnd();
      nextVal = prefix ? prefix + "\n\n" + summaryBlock : summaryBlock;
    } else {
      var trimmed = currentVal.trimEnd();
      nextVal = trimmed ? trimmed + "\n\n" + summaryBlock : summaryBlock;
    }
    if (nextVal.length > 500) {
      nextVal = nextVal.slice(0, 500);
    }
    msgEl.value = nextVal;
    state.contactDraft.message = nextVal;
    persistState();
    updateCharCounter();
    clearFieldError("message");

    var contactSec = $("contact-section");
    if (contactSec) {
      contactSec.scrollIntoView({ behavior: "smooth", block: "start" });
    }
    showToast("已将对比方案与排期非破坏带入合作留言");
  }

  // =========================================================================
  // 8. 合作咨询表单实时校验、防连点锁、503 重试与复制反馈
  // =========================================================================
  function updateCharCounter() {
    var msgEl = $("contact-message");
    var counter = $("contact-char-counter");
    if (!msgEl || !counter) return;
    var len = msgEl.value.trim().length;
    counter.textContent = len + " / 500";
  }

  function showFormError(msg, field, retryable) {
    var box = $("contact-error");
    var textEl = $("contact-error-text");
    var retryBtn = $("contact-retry-btn");
    if (box) box.hidden = false;
    if (textEl) textEl.textContent = msg;
    if (retryBtn) retryBtn.hidden = !retryable;

    ["name", "email", "message"].forEach(function (f) {
      var inputEl = $("contact-" + f);
      var fieldWrap = inputEl && inputEl.closest(".form-field");
      if (fieldWrap) {
        if (field === f) fieldWrap.classList.add("has-error");
        else fieldWrap.classList.remove("has-error");
      }
    });
  }

  function clearFieldError(field) {
    var inputEl = $("contact-" + field);
    var fieldWrap = inputEl && inputEl.closest(".form-field");
    if (fieldWrap) fieldWrap.classList.remove("has-error");

    var box = $("contact-error");
    if (!box || box.hidden) return;
    if (field === "name" && inputEl.value.trim().length > 0) {
      box.hidden = true;
    } else if (field === "email" && /^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/.test(inputEl.value.trim())) {
      box.hidden = true;
    } else if (field === "message") {
      var len = inputEl.value.trim().length;
      if (len >= 10 && len <= 500) box.hidden = true;
    }
  }

  function handleContactSubmit(e) {
    if (e) e.preventDefault();
    if (isSubmitting) return;

    var name = ($("contact-name").value || "").trim();
    var email = ($("contact-email").value || "").trim();
    var message = ($("contact-message").value || "").trim();

    if (!name || name.length > 60) {
      showFormError("请填写有效的姓名或团队称呼（1～60 字）。", "name", false);
      $("contact-name").focus();
      return;
    }
    if (!/^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/.test(email)) {
      showFormError("请填写格式正确的回复邮箱地址。", "email", false);
      $("contact-email").focus();
      return;
    }
    if (message.length < 10 || message.length > 500) {
      showFormError("合作留言需在 10～500 字之间（当前 " + message.length + " 字）。", "message", false);
      $("contact-message").focus();
      return;
    }

    var submitBtn = $("contact-submit");
    var errBox = $("contact-error");
    if (errBox) errBox.hidden = true;

    isSubmitting = true;
    if (submitBtn) {
      submitBtn.disabled = true;
      submitBtn.textContent = "正在提交咨询单…";
    }

    ApiClient.submitInquiry({
      name: name,
      email: email,
      message: message,
      comparedProjectIds: state.comparedIds.slice(),
      planSnapshot: {
        modeId: state.plan.modeId,
        addonIds: state.plan.addonIds.slice(),
        scaleId: state.plan.scaleId,
        startWeek: state.plan.startWeek
      }
    })
      .then(function (res) {
        isSubmitting = false;
        if (submitBtn) {
          submitBtn.disabled = false;
          submitBtn.textContent = "提交合作咨询单";
        }
        var receiptEl = $("contact-receipt");
        var idTitle = $("receipt-id-title");
        var summaryPre = $("receipt-summary");
        if (idTitle) idTitle.textContent = "回执单号：" + res.inquiryId;
        if (summaryPre) summaryPre.textContent = res.formattedSummary;
        if (receiptEl) receiptEl.hidden = false;
        showToast("咨询单提交成功：" + res.inquiryId);
      })
      .catch(function (err) {
        isSubmitting = false;
        if (submitBtn) {
          submitBtn.disabled = false;
          submitBtn.textContent = "提交合作咨询单";
        }
        var msg = (err && err.message) || "提交失败，请检查输入或稍后重试。";
        var retryable = Boolean(err && err.retryable);
        showFormError(msg, err && err.field, retryable);
      });
  }

  function copyReceiptSummary() {
    var btn = $("contact-copy");
    var pre = $("receipt-summary");
    if (!btn || !pre) return;
    var text = pre.textContent || "";

    // 100ms 内同步切换按钮状态提供瞬时反馈
    btn.textContent = "已复制 ✓";
    btn.setAttribute("data-copied", "true");
    setTimeout(function () {
      btn.textContent = "复制回执摘要";
      btn.removeAttribute("data-copied");
    }, 2000);

    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      navigator.clipboard.writeText(text).catch(function () {
        fallbackCopyText(text);
      });
    } else {
      fallbackCopyText(text);
    }
  }

  function fallbackCopyText(text) {
    try {
      var ta = document.createElement("textarea");
      ta.value = text;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      document.body.removeChild(ta);
    } catch (e) {}
  }

  // =========================================================================
  // 9. 状态联动与事件绑定
  // =========================================================================
  function renderAllAfterStateMutation() {
    renderFavoriteFilterButton();
    renderCatalog(lastQueryResult);
    renderCompareBar();
    renderPlannerControls();
    updateUndoRedoButtons();
    triggerPlanEvaluation();
    if (state.favoritesOnly) {
      triggerCatalogQuery();
    }
  }

  function toggleFavorite(id) {
    commitWorkbenchMutation(function () {
      var idx = state.favorites.indexOf(id);
      if (idx === -1) state.favorites.push(id);
      else state.favorites.splice(idx, 1);
    });
    renderFavoriteFilterButton();
    if (state.favoritesOnly) {
      triggerCatalogQuery();
    } else {
      renderCatalog(lastQueryResult);
    }
  }

  function toggleCompare(id) {
    var idx = state.comparedIds.indexOf(id);
    if (idx === -1 && state.comparedIds.length >= MAX_COMPARE) {
      showToast("最多同时横向对比 " + MAX_COMPARE + " 份项目方案，请先移除一项");
      return;
    }
    commitWorkbenchMutation(function () {
      var curIdx = state.comparedIds.indexOf(id);
      if (curIdx === -1) state.comparedIds.push(id);
      else state.comparedIds.splice(curIdx, 1);
    });
    renderCatalog(lastQueryResult);
    renderCompareBar();
    renderContactContextPreview();
    if (currentRoute.view === "detail" && currentRoute.type === "project" && currentRoute.id === id) {
      var footerBtn = document.querySelector('#detail-footer [data-action="toggle-compare"]');
      if (footerBtn) {
        var active = state.comparedIds.indexOf(id) !== -1;
        footerBtn.textContent = active ? "✓ 已加入对比篮" : "+ 加入横向对比篮";
      }
    }
  }

  function resetAllFiltersAndSearch() {
    state.query = "";
    state.category = "all";
    state.favoritesOnly = false;
    var searchInput = $("search-input");
    var clearBtn = $("search-clear-btn");
    if (searchInput) searchInput.value = "";
    if (clearBtn) clearBtn.hidden = true;
    renderCategoryOptions();
    renderFavoriteFilterButton();
    triggerCatalogQuery();
  }

  function bindEvents() {
    // 主题切换
    $("btn-theme-toggle").addEventListener("click", function () {
      applyTheme(state.theme === "dark" ? "light" : "dark");
      if (!$("compare-backdrop").hidden) {
        renderCompareSvgChart(getComparedProjects());
      }
    });

    // 撤销与重做按钮
    $("btn-undo").addEventListener("click", performUndo);
    $("btn-redo").addEventListener("click", performRedo);

    // 全局键盘快捷键（输入框内不劫持原生撤销/重做）
    document.addEventListener("keydown", function (e) {
      handleModalFocusTrap(e);
      if (!(e.ctrlKey || e.metaKey) || e.altKey) return;
      var activeTag = document.activeElement && document.activeElement.tagName;
      var isEditable =
        activeTag === "INPUT" ||
        activeTag === "TEXTAREA" ||
        activeTag === "SELECT" ||
        (document.activeElement && document.activeElement.isContentEditable);
      if (isEditable) return;

      var key = (e.key || "").toLowerCase();
      if (key === "z" && !e.shiftKey) {
        e.preventDefault();
        performUndo();
      } else if (key === "y" || (key === "z" && e.shiftKey)) {
        e.preventDefault();
        performRedo();
      }
    });

    // 搜索框（含中文输入法保护与显式清空按钮）
    var searchInput = $("search-input");
    var searchClearBtn = $("search-clear-btn");
    searchInput.addEventListener("compositionstart", function () {
      isComposing = true;
    });
    searchInput.addEventListener("compositionend", function () {
      isComposing = false;
      state.query = searchInput.value;
      searchClearBtn.hidden = !state.query;
      triggerCatalogQuery();
    });
    searchInput.addEventListener("input", function () {
      searchClearBtn.hidden = !searchInput.value;
      if (isComposing) return;
      state.query = searchInput.value;
      triggerCatalogQuery();
    });
    searchClearBtn.addEventListener("click", function () {
      searchInput.value = "";
      searchClearBtn.hidden = true;
      state.query = "";
      triggerCatalogQuery();
      searchInput.focus();
    });

    // 分类筛选
    $("category-filter").addEventListener("click", function (e) {
      var btn = e.target.closest("[data-category]");
      if (!btn) return;
      state.category = btn.getAttribute("data-category");
      renderCategoryOptions();
      triggerCatalogQuery();
    });

    // 只看已收藏
    $("favorite-filter-btn").addEventListener("click", function () {
      state.favoritesOnly = !state.favoritesOnly;
      renderFavoriteFilterButton();
      triggerCatalogQuery();
    });

    // 排序
    $("sort-control").addEventListener("change", function (e) {
      state.sortBy = e.target.value;
      triggerCatalogQuery();
    });

    // 空状态恢复与建议词
    $("empty-reset-btn").addEventListener("click", resetAllFiltersAndSearch);
    $("empty-state").addEventListener("click", function (e) {
      var chip = e.target.closest("[data-suggest]");
      if (!chip) return;
      var word = chip.getAttribute("data-suggest");
      state.query = word;
      state.category = "all";
      state.favoritesOnly = false;
      searchInput.value = word;
      searchClearBtn.hidden = false;
      renderCategoryOptions();
      renderFavoriteFilterButton();
      triggerCatalogQuery();
    });

    // 列表卡片事件委托
    $("catalog-results").addEventListener("click", function (e) {
      var btn = e.target.closest("[data-action]");
      if (!btn) return;
      var action = btn.getAttribute("data-action");
      var id = btn.getAttribute("data-id");
      if (action === "open-project") openDetail("project", id, true);
      else if (action === "open-article") openDetail("article", id, true);
      else if (action === "toggle-fav") toggleFavorite(id);
      else if (action === "toggle-compare") toggleCompare(id);
    });

    // 详情视图操作
    $("detail-back").addEventListener("click", function () {
      closeDetailToList(true);
    });
    $("article-prev").addEventListener("click", function () {
      var tid = this.dataset.targetId;
      if (tid) openDetail("article", tid, true);
    });
    $("article-next").addEventListener("click", function () {
      var tid = this.dataset.targetId;
      if (tid) openDetail("article", tid, true);
    });
    $("detail-footer").addEventListener("click", function (e) {
      var navBtn = e.target.closest("[data-nav-article]");
      if (navBtn) {
        openDetail("article", navBtn.getAttribute("data-nav-article"), true);
        return;
      }
      var cmpBtn = e.target.closest('[data-action="toggle-compare"]');
      if (cmpBtn) {
        toggleCompare(cmpBtn.getAttribute("data-id"));
      }
    });
    $("toc-list").addEventListener("click", function (e) {
      var link = e.target.closest("a[data-toc-target]");
      if (!link) return;
      e.preventDefault();
      var target = document.getElementById(link.getAttribute("data-toc-target"));
      if (target) target.scrollIntoView({ behavior: "smooth", block: "start" });
    });

    global.addEventListener("scroll", updateActiveTocOnScroll, { passive: true });
    global.addEventListener("hashchange", function () {
      var next = parseHashRoute();
      if (next.view === "detail") {
        if (currentRoute.view !== "detail" || currentRoute.type !== next.type || currentRoute.id !== next.id) {
          openDetail(next.type, next.id, false);
        }
      } else if (currentRoute.view === "detail") {
        closeDetailToList(false);
      }
    });

    // 对比栏与对比弹窗
    $("compare-bar").addEventListener("click", function (e) {
      var rm = e.target.closest('[data-action="remove-compare"]');
      if (rm) {
        toggleCompare(rm.getAttribute("data-id"));
      }
    });
    $("compare-clear").addEventListener("click", function () {
      commitWorkbenchMutation(function () {
        state.comparedIds = [];
      });
      renderCatalog(lastQueryResult);
      renderCompareBar();
      renderContactContextPreview();
    });
    $("compare-open").addEventListener("click", function () {
      openComparePanel(this);
    });
    $("compare-close").addEventListener("click", closeComparePanel);
    $("compare-backdrop").addEventListener("click", function (e) {
      if (e.target === this) closeComparePanel();
    });

    // 排期与预算工作台
    $("est-mode-list").addEventListener("click", function (e) {
      var btn = e.target.closest("[data-mode-id]");
      if (!btn) return;
      var modeId = btn.getAttribute("data-mode-id");
      if (commitWorkbenchMutation(function () {
        state.plan.modeId = modeId;
      })) {
        renderPlannerControls();
        triggerPlanEvaluation();
      }
    });

    $("est-addon-list").addEventListener("click", function (e) {
      var btn = e.target.closest("[data-addon-id]");
      if (!btn) return;
      var addonId = btn.getAttribute("data-addon-id");
      if (commitWorkbenchMutation(function () {
        var idx = state.plan.addonIds.indexOf(addonId);
        if (idx === -1) state.plan.addonIds.push(addonId);
        else state.plan.addonIds.splice(idx, 1);
      })) {
        renderPlannerControls();
        triggerPlanEvaluation();
      }
    });

    $("est-scale").addEventListener("change", function (e) {
      var val = e.target.value;
      if (commitWorkbenchMutation(function () {
        state.plan.scaleId = val;
      })) {
        triggerPlanEvaluation();
      }
    });

    $("est-start-week").addEventListener("click", function (e) {
      var btn = e.target.closest("[data-week]");
      if (!btn) return;
      var week = btn.getAttribute("data-week");
      if (commitWorkbenchMutation(function () {
        state.plan.startWeek = week;
      })) {
        renderPlannerControls();
        triggerPlanEvaluation();
      }
    });

    $("est-conflict-actions").addEventListener("click", function (e) {
      var btn = e.target.closest("#btn-resolve-conflict");
      if (!btn) return;
      var freeWeek = btn.getAttribute("data-free-week");
      if (freeWeek && commitWorkbenchMutation(function () {
        state.plan.startWeek = freeWeek;
      })) {
        renderPlannerControls();
        triggerPlanEvaluation();
        showToast("已顺延至空闲档期 " + freeWeek);
      }
    });

    $("est-reset").addEventListener("click", function () {
      if (!bootstrapData || !bootstrapData.defaultPlan) return;
      var def = bootstrapData.defaultPlan;
      if (commitWorkbenchMutation(function () {
        state.plan = {
          modeId: def.modeId,
          addonIds: (def.addonIds || []).slice(),
          scaleId: def.scaleId,
          startWeek: def.startWeek
        };
      })) {
        renderPlannerControls();
        triggerPlanEvaluation();
        showToast("已重置为默认排期配置");
      }
    });

    $("est-apply-to-contact").addEventListener("click", applyWorkbenchToContact);

    // 合作咨询表单与草稿保存
    $("contact-name").addEventListener("input", function () {
      state.contactDraft.name = this.value;
      persistState();
      clearFieldError("name");
    });
    $("contact-email").addEventListener("input", function () {
      state.contactDraft.email = this.value;
      persistState();
      clearFieldError("email");
    });
    $("contact-message").addEventListener("input", function () {
      state.contactDraft.message = this.value;
      persistState();
      updateCharCounter();
      clearFieldError("message");
    });
    $("contact-form").addEventListener("submit", handleContactSubmit);
    $("contact-retry-btn").addEventListener("click", function () {
      handleContactSubmit();
    });
    $("contact-copy").addEventListener("click", copyReceiptSummary);
  }

  // =========================================================================
  // 10. 启动入口
  // =========================================================================
  function renderProfile(profile) {
    if ($("header-studio-name")) $("header-studio-name").textContent = profile.studio || profile.name;
    if ($("hero-location")) $("hero-location").textContent = profile.location;
    if ($("hero-title")) $("hero-title").textContent = profile.title;
    if ($("hero-tagline")) $("hero-tagline").textContent = profile.tagline;
    if ($("hero-bio")) $("hero-bio").textContent = profile.bio;
    if ($("demo-notice")) $("demo-notice").textContent = profile.demoNotice;
    if ($("contact-email-display")) $("contact-email-display").textContent = profile.contactEmail;
    if ($("contact-email-note")) $("contact-email-note").textContent = profile.contactEmailNote;

    var metricsEl = $("hero-metrics");
    if (metricsEl && Array.isArray(profile.metrics)) {
      metricsEl.innerHTML = profile.metrics
        .map(function (m) {
          return (
            '<div class="metric-item"><dt>' +
            escapeHtml(m.label) +
            "</dt><dd>" +
            escapeHtml(m.value) +
            "</dd></div>"
          );
        })
        .join("");
    }
  }

  function hydrateContactDraft() {
    if ($("contact-name")) $("contact-name").value = state.contactDraft.name || "";
    if ($("contact-email")) $("contact-email").value = state.contactDraft.email || "";
    if ($("contact-message")) $("contact-message").value = state.contactDraft.message || "";
    updateCharCounter();
  }

  function bootstrap() {
    loadPersistedState();
    applyTheme(state.theme);
    hydrateContactDraft();
    bindEvents();
    updateUndoRedoButtons();

    ApiClient.getBootstrap()
      .then(function (data) {
        bootstrapData = data;
        if (!localStorage.getItem(STORAGE_KEY) && data.defaultPlan) {
          state.plan = {
            modeId: data.defaultPlan.modeId,
            addonIds: (data.defaultPlan.addonIds || []).slice(),
            scaleId: data.defaultPlan.scaleId,
            startWeek: data.defaultPlan.startWeek
          };
        }
        renderProfile(data.profile);
        renderCategoryOptions();
        renderSortOptions();
        renderFavoriteFilterButton();
        renderPlannerControls();

        return Promise.all([triggerCatalogQuery(), triggerPlanEvaluation()]);
      })
      .then(function () {
        renderCompareBar();
        renderContactContextPreview();
        var initialRoute = parseHashRoute();
        if (initialRoute.view === "detail") {
          openDetail(initialRoute.type, initialRoute.id, false);
        }
      })
      .catch(function (err) {
        showToast("初始化失败：" + ((err && err.message) || "未知错误"));
      });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", bootstrap);
  } else {
    bootstrap();
  }
})(window);
