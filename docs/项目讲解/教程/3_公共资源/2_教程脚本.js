/*
 * 双层讲解教程的公共脚本（来自 dual-explain skill 课程模式，复制到项目的 docs/<序号>_教程/3_公共资源/2_教程脚本.js）：
 *   - 课程页外框：顶栏、侧边栏目录、"标记已学完"、上一课/下一课
 *   - 学习进度保存在 localStorage（只在本浏览器，可随时取消）
 *   - 代码块：<script type="text/x-code" data-name data-lang> → 高亮 + 复制按钮
 *   - 测验：.quiz[data-answer]
 *   - 双层讲解：.term[data-plain][data-pro] → 悬停 / 键盘聚焦 / 点击弹出两层解释；本课末尾自动汇总"本课术语"
 *   - 教程首页的课程卡片
 *
 * 课程页只需要：<body data-course="build" data-lesson="3"><main class="lesson">…</main>
 * 复制到项目后，只需修改下面的"配置"一节。
 */
(function () {
  'use strict';

  /* ============================================================ 配置（按项目修改） */

  // 由 scripts/init_course.py 生成；修改课程列表请重新运行脚本，而不是手改
  var COURSES = {
    "basics": {
      title: "遥感栅格处理入门",
      dir: "2_遥感栅格处理入门",
      lessons: [
        ["1_栅格影像与地理参考.html", "栅格影像：像素怎样知道自己在地球上哪里"],
        ["2_坐标系与米制面积.html", "坐标系：为什么面积不能在经纬度里算"],
        ["3_窗口读取与影像金字塔.html", "窗口读取与金字塔：5 GB 的图怎样只读一小块"],
        ["4_从掩膜到多边形.html", "从掩膜到多边形：形态学、连通域与矢量化"],
        ["5_矢量几何运算.html", "矢量几何：并集、裁剪、修复与空间索引"],
        ["6_周期图与相位.html", "周期图与相位：从一堆树心里找出种植格网"],
      ],
    },
    "build": {
      title: "从零构建空地检测",
      dir: "4_从零构建空地检测",
      lessons: [
        ["1_课程导读.html", "课程导读：一张 5 GB 航拍图要变成什么"],
        ["2_需求与架构选型.html", "需求与架构：为什么是三层、为什么主链路不走 HTTP"],
        ["3_树冠判定的三次改判.html", "树冠判定：从绿度阈值到高度 + 分割双证据"],
        ["4_跨瓦片缝合.html", "跨瓦片缝合：18% 的面积是同一片地算了两遍"],
        ["5_种植格网与局部相位.html", "种植格网：放样点从 3.32 m 到 0.54 m"],
        ["6_没有真值时怎样证明更好.html", "没有真值时怎样证明更好：不变性、独立裁判与冻结"],
      ],
    },
    "impl": {
      title: "动手实现空地检测",
      dir: "5_动手实现空地检测",
      lessons: [
        ["1_项目结构与分层.html", "项目结构与分层：三种语言、两条通道"],
        ["2_反复出现的设计模式.html", "设计模式：唯一入口、指纹缓存、事件流与共用夹具"],
        ["3_检测管线代码走读.html", "检测管线走读：从一块瓦片到一个放样点"],
        ["4_宿主与通信.html", "宿主与通信：Rust 怎样拉起 Python、读进度、切影像"],
        ["5_前端状态与复核.html", "前端：状态仓库、撤销栈与重跑合并"],
        ["6_动手加一个功能.html", "动手加一个功能：给放样点去重写一个新测试"],
      ],
    },
  };

  // 学习进度在 localStorage 中的键名
  var STORE_KEY = "fgd-tutorial-progress";

  // 从课程页出发的相对路径；没有对应文档时为 null
  var DOCS_HOME = "../../../文档索引.md";
  var GUIDE = null;

  // 单次讲解（docs/ai-explained/index.html）的目录；项目里没有讲解时为 null（init_course.py 自动探测）
  var EXPLAINED = "../../ai-explained/index.html";

  // 顶栏图标（内联 SVG）
  var LOGO =
    '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="4" y="2.5" width="16" height="19" rx="3" fill="#fff" stroke="#23211e" stroke-width="1.6"/><path d="M8 8.5h8M8 12h8M8 15.5h5" stroke="#23211e" stroke-width="1.6" stroke-linecap="round"/></svg>';

  /* ============================================================ 以下一般不需要修改 */

  /* ------------------------------------------------------------ 进度 */

  // localStorage 不可用（隐私模式、file:// 受限）时退回内存，只在本次浏览有效
  var memoryProgress = {};

  function readProgress() {
    try {
      var raw = localStorage.getItem(STORE_KEY);
      return raw ? JSON.parse(raw) || {} : memoryProgress;
    } catch (e) {
      return memoryProgress;
    }
  }

  function writeProgress(progress) {
    memoryProgress = progress;
    try {
      localStorage.setItem(STORE_KEY, JSON.stringify(progress));
    } catch (e) {
      /* 不能持久化时只保留在内存中 */
    }
  }

  function isDone(progress, course, n) {
    return (progress[course] || []).indexOf(n) !== -1;
  }

  function setDone(course, n, done) {
    var progress = readProgress();
    var list = (progress[course] || []).filter(function (x) {
      return x !== n;
    });
    if (done) list.push(n);
    progress[course] = list.sort(function (a, b) {
      return a - b;
    });
    writeProgress(progress);
  }

  /* ------------------------------------------------------------ 工具 */

  function el(tag, attrs, children) {
    var node = document.createElement(tag);
    if (attrs) {
      Object.keys(attrs).forEach(function (key) {
        if (key === 'text') node.textContent = attrs[key];
        else if (key === 'className') node.className = attrs[key];
        else node.setAttribute(key, attrs[key]);
      });
    }
    (children || []).forEach(function (child) {
      if (child) node.append(child);
    });
    return node;
  }

  function each(selector, fn, root) {
    Array.prototype.forEach.call((root || document).querySelectorAll(selector), fn);
  }

  /* ------------------------------------------------------------ 代码块 */

  var KEYWORDS =
    /\b(const|let|var|function|return|async|await|if|else|for|of|in|new|class|true|false|null|undefined|try|catch|finally|throw|typeof|this|while|break|continue|import|export|from|default|interface|type|extends|implements|as)\b/g;

  var TOKENS = {
    js: /(\/\/[^\n]*|\/\*[\s\S]*?\*\/|"(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*'|`(?:[^`\\]|\\.)*`)/g,
    json: /("(?:[^"\\\n]|\\.)*")/g,
    css: /(\/\*[\s\S]*?\*\/|"(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*')/g,
    html: /(<!--[\s\S]*?-->|"(?:[^"\\\n]|\\.)*")/g,
    bash: /(#[^\n]*|"(?:[^"\\\n]|\\.)*"|'[^'\n]*')/g,
  };
  TOKENS.ts = TOKENS.js;
  TOKENS.tsx = TOKENS.js;

  function escapeHtml(text) {
    return text.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
  }

  function highlight(source, lang) {
    var pattern = TOKENS[lang];
    if (!pattern) return escapeHtml(source);
    var withKeywords = lang === 'js' || lang === 'ts' || lang === 'tsx';
    var out = '';
    var last = 0;
    source.replace(pattern, function (match, _group, offset) {
      var plain = escapeHtml(source.slice(last, offset));
      out += withKeywords ? plain.replace(KEYWORDS, '<span class="tok-k">$1</span>') : plain;
      var isComment = /^(\/\/|\/\*|<!--|#)/.test(match);
      out += '<span class="' + (isComment ? 'tok-c' : 'tok-s') + '">' + escapeHtml(match) + '</span>';
      last = offset + match.length;
      return match;
    });
    var tail = escapeHtml(source.slice(last));
    out += withKeywords ? tail.replace(KEYWORDS, '<span class="tok-k">$1</span>') : tail;
    return out;
  }

  function dedent(text) {
    var lines = text.replace(/^\n+|\s+$/g, '').split('\n');
    var indent = Infinity;
    lines.forEach(function (line) {
      if (line.trim()) indent = Math.min(indent, line.match(/^ */)[0].length);
    });
    return lines
      .map(function (line) {
        return line.slice(indent === Infinity ? 0 : indent);
      })
      .join('\n');
  }

  function renderCode() {
    each('script[type="text/x-code"]', function (block) {
      // 片段中的 "<\/script>" 还原为真正的结束标签
      var source = dedent(block.textContent.replace(/<\\\/script>/g, '<' + '/script>'));
      var lang = block.getAttribute('data-lang') || 'text';
      var name = block.getAttribute('data-name') || lang;
      var code = el('code');
      code.innerHTML = highlight(source, lang);
      var copy = el('button', { type: 'button', className: 'code__copy', text: '复制' });
      copy.addEventListener('click', function () {
        var ok = function () {
          copy.textContent = '已复制';
          setTimeout(function () {
            copy.textContent = '复制';
          }, 1500);
        };
        if (navigator.clipboard && navigator.clipboard.writeText) {
          navigator.clipboard.writeText(source).then(ok, function () {
            copy.textContent = '请手动选择复制';
          });
        } else {
          copy.textContent = '请手动选择复制';
        }
      });
      var wrap = el('div', { className: 'code' }, [
        el('div', { className: 'code__bar' }, [el('span', { text: name }), copy]),
        el('pre', null, [code]),
      ]);
      block.replaceWith(wrap);
    });
  }

  /* ------------------------------------------------------------ 测验 */

  function setupQuizzes() {
    each('.quiz', function (quiz) {
      var answer = Number(quiz.getAttribute('data-answer')) - 1;
      var buttons = quiz.querySelectorAll('.quiz__opts button');
      var explain = quiz.querySelector('.quiz__explain');
      Array.prototype.forEach.call(buttons, function (button, index) {
        button.type = 'button';
        button.addEventListener('click', function () {
          Array.prototype.forEach.call(buttons, function (b, i) {
            b.disabled = true;
            if (i === answer) b.classList.add('is-right');
          });
          if (index !== answer) button.classList.add('is-wrong');
          if (explain) {
            explain.hidden = false;
            explain.insertBefore(el('strong', { text: index === answer ? '答对了。' : '再想想：' }), explain.firstChild);
          }
        });
      });
    });
  }

  /* ------------------------------------------------------------ 双层讲解 */

  var pop = null;
  var popOwner = null;
  var hideTimer = 0;

  function showTerm(term) {
    clearTimeout(hideTimer);
    if (popOwner === term && pop) return;
    hideTerm(true);
    pop = el('div', { className: 'term-pop', role: 'tooltip' }, [
      el('div', { className: 'term-pop__title', text: term.textContent.trim() }),
      el('div', { className: 'term-pop__layer term-pop__layer--plain' }, [
        el('b', { text: '💡 打个比方' }),
        el('span', { text: term.getAttribute('data-plain') || '' }),
      ]),
      el('div', { className: 'term-pop__layer term-pop__layer--pro' }, [
        el('b', { text: '📐 准确地说' }),
        el('span', { text: term.getAttribute('data-pro') || '' }),
      ]),
    ]);
    pop.addEventListener('mouseenter', function () {
      clearTimeout(hideTimer);
    });
    pop.addEventListener('mouseleave', scheduleHide);
    document.body.append(pop);
    popOwner = term;
    term.classList.add('is-open');
    term.setAttribute('aria-expanded', 'true');

    // 优先放在术语下方；下方放不下时放到上方；水平方向不超出窗口
    var r = term.getBoundingClientRect();
    var w = pop.offsetWidth;
    var h = pop.offsetHeight;
    var left = Math.min(Math.max(8, r.left + r.width / 2 - w / 2), window.innerWidth - w - 8);
    var top = r.bottom + 8;
    if (top + h > window.innerHeight - 8 && r.top - h - 8 > 0) top = r.top - h - 8;
    pop.style.left = left + window.scrollX + 'px';
    pop.style.top = top + window.scrollY + 'px';
  }

  function hideTerm(immediate) {
    if (!pop) return;
    if (!immediate && popOwner && popOwner.matches(':focus')) return;
    pop.remove();
    pop = null;
    if (popOwner) {
      popOwner.classList.remove('is-open');
      popOwner.setAttribute('aria-expanded', 'false');
    }
    popOwner = null;
  }

  function scheduleHide() {
    clearTimeout(hideTimer);
    hideTimer = setTimeout(function () {
      hideTerm(false);
    }, 180);
  }

  function setupTerms() {
    each('.term', function (term) {
      term.setAttribute('tabindex', '0');
      term.setAttribute('role', 'button');
      term.setAttribute('aria-expanded', 'false');
      term.addEventListener('mouseenter', function () {
        showTerm(term);
      });
      term.addEventListener('mouseleave', scheduleHide);
      term.addEventListener('focus', function () {
        showTerm(term);
      });
      term.addEventListener('blur', function () {
        hideTerm(true);
      });
      // 触屏没有悬停：点击切换
      term.addEventListener('click', function (e) {
        e.stopPropagation();
        if (popOwner === term) hideTerm(true);
        else showTerm(term);
      });
    });
    document.addEventListener('click', function (e) {
      if (pop && !pop.contains(e.target)) hideTerm(true);
    });
    document.addEventListener('keydown', function (e) {
      if (e.key === 'Escape') hideTerm(true);
    });
    // 卡片按文档坐标定位，滚动时会跟着术语一起移动，所以不在滚动时关闭
    // （键盘 Tab 聚焦术语会触发浏览器自动滚动，若滚动即关闭，卡片会一闪而过）；窗口尺寸变化时位置会失效，才关闭
    window.addEventListener('resize', function () {
      hideTerm(true);
    });
  }

  /** 课程末尾的"本课术语"：汇总本页所有 .term，方便复习 */
  function buildGlossary(container) {
    var seen = {};
    var items = [];
    each('.term', function (term) {
      var name = term.textContent.trim();
      if (seen[name]) return;
      seen[name] = true;
      items.push(
        el('div', null, [
          el('dt', { text: name }),
          el('dd', null, [
            el('span', { className: 'g-plain', text: term.getAttribute('data-plain') || '' }),
            el('span', { className: 'g-pro', text: term.getAttribute('data-pro') || '' }),
          ]),
        ])
      );
    }, container);
    if (!items.length) return null;
    return el('section', { className: 'glossary' }, [
      el('h2', { id: 'glossary', text: '本课术语（' + items.length + '）' }),
      el('dl', null, items),
    ]);
  }

  /* ------------------------------------------------------------ 课程页外框 */

  function buildLesson(courseKey, lessonNo) {
    var course = COURSES[courseKey];
    var main = document.querySelector('main.lesson');
    if (!course || !main) return;

    var inner = el('div', { className: 'lesson__inner' });
    while (main.firstChild) inner.append(main.firstChild);
    main.append(inner);

    var current = course.lessons[lessonNo - 1];

    // 顶栏
    var logo = el('a', { className: 'topbar__logo', href: '../1_教程首页.html', 'aria-label': '教程首页' });
    logo.innerHTML = LOGO;
    var progressLabel = el('span', { className: 'topbar__progress' });
    var crumbs = el('div', { className: 'topbar__crumbs' });
    if (DOCS_HOME) crumbs.append(el('a', { href: DOCS_HOME, text: '项目文档' }), ' / ');
    crumbs.append(
      el('a', { href: '../1_教程首页.html', text: '教程' }),
      ' / ',
      el('a', { href: course.lessons[0][0], text: course.title }),
      ' / ' + current[1]
    );
    var topbar = el('header', { className: 'topbar' }, [logo, crumbs, progressLabel]);

    // 侧边栏
    var list = el('ol');
    course.lessons.forEach(function (lesson, i) {
      var n = i + 1;
      var link = el('a', { href: lesson[0] }, [
        el('span', { className: 'sidebar__num', text: String(n) }),
        el('span', { text: lesson[1] }),
        lesson[2] === 'draft' ? el('span', { className: 'draft-tag', text: '编写中' }) : null,
      ]);
      if (n === lessonNo) link.setAttribute('aria-current', 'page');
      list.append(el('li', null, [link]));
    });
    var sidebar = el('nav', { className: 'sidebar', 'aria-label': '课程目录' }, [
      el('p', { className: 'sidebar__title', text: course.title }),
      list,
      DOCS_HOME || GUIDE || EXPLAINED
        ? el('div', { className: 'sidebar__other' }, [
            el('p', { className: 'sidebar__title', text: '相关文档' }),
            DOCS_HOME ? el('a', { href: DOCS_HOME, text: '项目文档首页 →' }) : null,
            EXPLAINED ? el('a', { href: EXPLAINED, text: '每次改动的讲解 →' }) : null,
            GUIDE ? el('a', { href: GUIDE, text: '教程编写规范 →' }) : null,
          ])
        : null,
    ]);

    function refreshProgress() {
      var p = readProgress();
      progressLabel.textContent = '进度 ' + (p[courseKey] || []).length + ' / ' + course.lessons.length;
      each('a', function (a, i) {
        a.classList.toggle('is-done', isDone(p, courseKey, i + 1));
      }, list);
    }

    // 标记已学完
    var doneButton = el('button', { type: 'button' });
    function renderDone() {
      var done = isDone(readProgress(), courseKey, lessonNo);
      doneButton.textContent = done ? '✓ 已学完（点击取消）' : '标记本课已学完';
      doneButton.className = done ? 'btn' : 'btn btn--primary';
    }
    doneButton.addEventListener('click', function () {
      setDone(courseKey, lessonNo, !isDone(readProgress(), courseKey, lessonNo));
      renderDone();
      refreshProgress();
    });
    var doneBox = el('div', { className: 'done-box' }, [
      el('p', { text: '读完了？标记一下，侧边栏和教程首页会显示进度（只保存在本浏览器）。' }),
      doneButton,
    ]);

    // 上一课 / 下一课
    var pager = el('nav', { className: 'pager', 'aria-label': '翻页' });
    var prev = course.lessons[lessonNo - 2];
    var next = course.lessons[lessonNo];
    if (prev) pager.append(el('a', { href: prev[0] }, [el('small', { text: '← 上一课' }), prev[1]]));
    if (next) pager.append(el('a', { href: next[0], className: 'next' }, [el('small', { text: '下一课 →' }), next[1]]));
    else pager.append(el('a', { href: '../1_教程首页.html', className: 'next' }, [el('small', { text: '完成 →' }), '回到教程首页']));

    var glossary = buildGlossary(inner);
    if (glossary) inner.append(glossary);
    inner.append(doneBox, pager);

    var layout = el('div', { className: 'layout' }, [sidebar]);
    main.replaceWith(layout);
    layout.append(main);
    document.body.prepend(topbar);

    renderDone();
    refreshProgress();
    document.title = current[1] + ' · ' + course.title;

    // 窄屏时目录是横向滚动条：把当前课滚到可见位置
    var currentLink = list.querySelector('[aria-current="page"]');
    window.addEventListener('load', function () {
      if (currentLink && list.scrollWidth > list.clientWidth) {
        list.scrollLeft = Math.max(0, currentLink.parentElement.offsetLeft - list.offsetLeft - 16);
      }
    });
  }

  /* ------------------------------------------------------------ 教程首页 */

  function buildHome() {
    var progress = readProgress();
    // 首页比课程页浅一层：EXPLAINED 去掉一个 ../
    var crumbs = document.querySelector('.topbar__crumbs');
    if (EXPLAINED && crumbs && !crumbs.querySelector('[data-explained]')) {
      crumbs.append(' · ', el('a', { href: EXPLAINED.replace(/^\.\.\//, ''), text: '每次改动的讲解', 'data-explained': '' }));
    }
    Object.keys(COURSES).forEach(function (key) {
      var course = COURSES[key];
      var card = document.querySelector('[data-course-card="' + key + '"]');
      if (!card) return;
      card.setAttribute('href', course.dir + '/' + course.lessons[0][0]);
      var list = card.querySelector('ol');
      course.lessons.forEach(function (lesson) {
        list.append(el('li', { text: lesson[1] + (lesson[2] === 'draft' ? '（编写中）' : '') }));
      });
      var done = (progress[key] || []).length;
      card.querySelector('.bar > span').style.width = Math.round((done / course.lessons.length) * 100) + '%';
      card.querySelector('small').textContent = '已学完 ' + done + ' / ' + course.lessons.length + ' 课';
    });
  }

  /* ------------------------------------------------------------ 启动 */

  function boot() {
    var body = document.body;
    var course = body.getAttribute('data-course');
    if (course) buildLesson(course, Number(body.getAttribute('data-lesson')));
    if (body.getAttribute('data-page') === 'home') buildHome();
    renderCode();
    setupQuizzes();
    setupTerms();
  }

  window.Tutorial = { COURSES: COURSES, highlight: highlight, el: el };

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot);
  else boot();
})();
