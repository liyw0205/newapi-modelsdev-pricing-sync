(() => {
  const entryId = "newapi-model-status-menu-entry";
  const linkClass = "newapi-model-status-menu-link";
  const label = "模型状态";
  const destination = "/model-status";
  let viewer = null;
  let activeMenuRoot = null;
  const mobile = () => window.innerWidth < 768;
  const appHeader = () => document.querySelector(".app-layout .semi-layout-header")
    || document.querySelector(".app-layout header")
    || document.querySelector(".semi-layout-header")
    || document.querySelector("header");

  const visible = (element) => {
    const rect = element.getBoundingClientRect();
    const style = window.getComputedStyle(element);
    return rect.width > 0 && rect.height > 0
      && style.display !== "none" && style.visibility !== "hidden";
  };

  const menuLinks = (root) => Array.from(root.querySelectorAll("a[href]"))
    .filter((link) => {
      if (!visible(link) || !link.textContent.trim()) return false;
      const rect = link.getBoundingClientRect();
      return rect.left < 440 && rect.height >= 20 && rect.height <= 80;
    });

  const findMenu = () => {
    const roots = Array.from(document.querySelectorAll(
      ".app-sider, [data-sidebar='sidebar'], [data-slot='sidebar'], aside, [class*='sidebar'], [class*='Sidebar'], [class*='sider'], [class*='Sider']",
    )).filter((root) => {
      if (root.matches("[data-slot='sidebar-wrapper']")) return false;
      if (!visible(root)) return false;
      const rect = root.getBoundingClientRect();
      return rect.left < 120 && rect.width >= 48 && rect.width <= 440
        && rect.height >= 160 && menuLinks(root).length >= 3;
    });

    roots.sort((a, b) => a.getBoundingClientRect().width - b.getBoundingClientRect().width);
    if (roots.length) return { root: roots[0], links: menuLinks(roots[0]) };
    return null;
  };

  const makeEntry = (template) => {
    const sourceItem = template.closest(
      "li, [role='menuitem'], [class*='menu-item'], [class*='MenuItem']",
    ) || template;
    const item = sourceItem.cloneNode(true);
    const link = item.matches("a[href]") ? item : item.querySelector("a[href]");
    if (!link) return null;
    item.querySelectorAll("[id]").forEach((element) => element.removeAttribute("id"));

    item.id = entryId;
    if (link !== item) link.id = `${entryId}-link`;
    link.classList.add(linkClass);
    link.setAttribute("href", destination);
    link.setAttribute("aria-label", label);
    link.removeAttribute("aria-current");
    link.removeAttribute("data-active");

    for (const element of [item, ...item.querySelectorAll("*")]) {
      element.removeAttribute("aria-current");
      for (const className of Array.from(element.classList)) {
        if (/active|selected|current/i.test(className)) element.classList.remove(className);
      }
    }

    const contentRoot = item.matches("a[href]")
      ? item.querySelector("[class*='sidebar-nav-item'], [class*='navigation-item']") || link
      : link;
    contentRoot.replaceChildren();
    const icon = document.createElement("span");
    icon.className = "newapi-model-status-icon";
    icon.setAttribute("aria-hidden", "true");
    for (const height of ["45%", "75%", "100%"]) {
      const bar = document.createElement("span");
      bar.style.height = height;
      icon.appendChild(bar);
    }
    const text = document.createElement("span");
    text.className = "newapi-model-status-label";
    text.textContent = label;
    contentRoot.append(icon, text);

    return item;
  };

  const entryLink = () => {
    const entry = document.getElementById(entryId);
    return entry?.matches("a[href]") ? entry : entry?.querySelector("a[href]");
  };

  const updateViewerPosition = () => {
    if (!viewer) return;
    const menu = findMenu();
    if (menu) activeMenuRoot = menu.root;
    const compact = mobile();
    const rect = activeMenuRoot?.getBoundingClientRect();
    const header = compact ? appHeader() : null;
    const top = header ? Math.ceil(header.getBoundingClientRect().bottom) : 64;
    viewer.style.top = compact ? `${top}px` : "0px";
    viewer.style.left = compact ? "0px" : `${Math.max(0, Math.round(rect?.right || 0))}px`;
  };

  const closeMobileSidebar = () => {
    const sidebar = document.querySelector(
      "[data-sidebar='sidebar'][data-mobile='true'][data-open], [data-slot='sidebar'][data-mobile='true'][data-open]",
    );
    if (sidebar) {
      const trigger = document.querySelector("button[data-sidebar='trigger']");
      const closeButton = sidebar.querySelector("button[data-slot='sheet-close']");
      if (trigger) {
        trigger.click();
        return;
      }
      if (closeButton) {
        closeButton.click();
        return;
      }
      sidebar.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
      return;
    }

    const header = appHeader();
    const button = Array.from((header || document).querySelectorAll("button")).find((candidate) => {
      const labelText = candidate.getAttribute("aria-label") || "";
      const hasCloseIcon = Array.from(candidate.querySelectorAll("[class]")).some((element) =>
        /close/i.test(element.getAttribute("class") || ""),
      );
      return hasCloseIcon
        || /关闭侧边栏|關閉側邊欄|close sidebar|fermer.*latérale|закрыть.*панель|サイドバー折りたたみ|đóng.*bên/i.test(labelText);
    });
    button?.click();
  };

  const closeViewer = () => {
    if (!viewer) return;
    viewer.remove();
    viewer = null;
    activeMenuRoot = null;
    const entry = document.getElementById(entryId);
    entry?.removeAttribute("data-model-status-active");
    entryLink()?.removeAttribute("aria-current");
  };

  const openViewer = (menuRoot) => {
    if (viewer) {
      closeViewer();
      return false;
    }
    activeMenuRoot = menuRoot;
    viewer = document.createElement("div");
    viewer.id = "newapi-model-status-embed";
    viewer.setAttribute("role", "region");
    viewer.setAttribute("aria-label", label);

    const frame = document.createElement("iframe");
    frame.src = `${destination}?embed=1`;
    frame.title = label;
    frame.setAttribute("loading", "eager");

    viewer.append(frame);
    document.body.appendChild(viewer);
    document.getElementById(entryId)?.setAttribute("data-model-status-active", "true");
    entryLink()?.setAttribute("aria-current", "page");
    updateViewerPosition();
    return true;
  };

  document.addEventListener("click", (event) => {
    if (!viewer || event.target.closest("#newapi-model-status-embed")
      || event.target.closest(`#${entryId}`)) return;
    const menu = activeMenuRoot;
    if (menu?.contains(event.target) && event.target.closest("a[href], button, [role='menuitem']")) {
      closeViewer();
    }
  }, true);
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") closeViewer();
  });
  window.addEventListener("resize", updateViewerPosition);

  const install = () => {
    const menu = findMenu();
    if (!menu) {
      document.getElementById(entryId)?.remove();
      return;
    }
    const existing = document.getElementById(entryId);
    if (existing && menu.root.contains(existing)) return;
    existing?.remove();

    const template = menu.links.find((link) => link !== menu.links[0]) || menu.links[0];
    const entry = makeEntry(template);
    const host = template.closest(
      "li, [role='menuitem'], [class*='menu-item'], [class*='MenuItem']",
    ) || template;
    const link = entry?.matches("a[href]") ? entry : entry?.querySelector("a[href]");
    if (!entry || !link || !host.parentElement) return;
    link.addEventListener("click", (event) => {
      if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      event.stopImmediatePropagation();
      if (openViewer(menu.root) && mobile()) closeMobileSidebar();
    });
    if (viewer) {
      entry.setAttribute("data-model-status-active", "true");
      link.setAttribute("aria-current", "page");
    }
    host.parentElement.appendChild(entry);
  };

  const style = document.createElement("style");
  style.textContent = `
    #${entryId} { list-style: none; }
    .${linkClass} { text-decoration: none; }
    #newapi-model-status-embed {
      position: fixed; top: 0; right: 0; bottom: 0; left: 0;
      z-index: 30; background: #f6f8fb;
    }
    #newapi-model-status-embed iframe { display: block; width: 100%; height: 100%; border: 0; }
    #${entryId}[data-model-status-active="true"] { background: rgba(100, 116, 139, 0.14); }
    .${linkClass} .newapi-model-status-icon {
      display: inline-flex; align-items: flex-end; justify-content: center;
      gap: 2px; width: 16px; height: 16px; flex: 0 0 16px;
    }
    .${linkClass} .newapi-model-status-icon span {
      display: block; width: 3px; border-radius: 1px; background: currentColor;
    }
  `;
  document.head.appendChild(style);

  const observer = new MutationObserver(() => {
    install();
    updateViewerPosition();
  });
  const start = () => {
    install();
    observer.observe(document.body, { childList: true, subtree: true });
  };
  if (document.body) start();
  else document.addEventListener("DOMContentLoaded", start, { once: true });
})();
