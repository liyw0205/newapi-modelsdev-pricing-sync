(() => {
  const entryId = "newapi-model-status-menu-entry";
  const linkClass = "newapi-model-status-menu-link";
  const label = "模型状态";
  const destination = "/model-status";
  let viewer = null;
  let activeMenuRoot = null;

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
    const appSider = document.querySelector(".app-sider");
    if (appSider) {
      if (!visible(appSider)) return null;
      const links = menuLinks(appSider);
      return links.length >= 3 ? { root: appSider, links } : null;
    }

    const roots = Array.from(document.querySelectorAll(
      "aside, [class*='sidebar'], [class*='Sidebar'], [class*='sider'], [class*='Sider']",
    )).filter((root) => {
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
    const compact = window.innerWidth < 720;
    const rect = activeMenuRoot?.getBoundingClientRect();
    const header = compact ? document.querySelector(".app-layout > header") : null;
    const top = header ? Math.ceil(header.getBoundingClientRect().bottom) : 64;
    viewer.style.top = compact ? `${top}px` : "0px";
    viewer.style.left = compact ? "0px" : `${Math.max(0, Math.round(rect?.right || 0))}px`;
  };

  const closeMobileSidebar = () => {
    const header = document.querySelector(".app-layout > header");
    if (!header) return;
    const button = Array.from(header.querySelectorAll("button")).find((candidate) => {
      const labelText = candidate.getAttribute("aria-label") || "";
      const iconClass = candidate.querySelector("svg")?.getAttribute("class") || "";
      return /close/i.test(iconClass)
        || /关闭侧边栏|關閉側邊欄|close sidebar/i.test(labelText);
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
    frame.src = destination;
    frame.title = label;
    frame.setAttribute("loading", "eager");

    const close = document.createElement("button");
    close.className = "newapi-model-status-close";
    close.type = "button";
    close.title = "关闭模型状态";
    close.setAttribute("aria-label", "关闭模型状态");
    close.addEventListener("click", closeViewer);

    viewer.append(frame, close);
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
    if (!menu) return;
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
      if (openViewer(menu.root) && window.innerWidth < 720) closeMobileSidebar();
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
      z-index: 98; background: #f6f8fb;
    }
    #newapi-model-status-embed iframe { display: block; width: 100%; height: 100%; border: 0; }
    #newapi-model-status-embed .newapi-model-status-close {
      position: absolute; top: 8px; right: 8px; z-index: 1; width: 32px; height: 32px;
      display: grid; place-items: center; border: 1px solid #cbd5e1; border-radius: 4px;
      background: #fff; color: #334155; cursor: pointer;
    }
    #newapi-model-status-embed .newapi-model-status-close::before,
    #newapi-model-status-embed .newapi-model-status-close::after {
      position: absolute; width: 14px; height: 2px; content: ""; background: currentColor;
    }
    #newapi-model-status-embed .newapi-model-status-close::before { transform: rotate(45deg); }
    #newapi-model-status-embed .newapi-model-status-close::after { transform: rotate(-45deg); }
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
