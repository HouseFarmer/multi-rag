import { useEffect, useRef, useState } from "react";

type Source = {
  chunk_id: string;
  doc_id?: string;
  filename?: string;
  page_no?: number;
  bbox?: string | null;
  content?: string;
  score?: number;
  confidence?: number;
};

type Msg = {
  role: "user" | "bot";
  text: string;
  sources?: Source[];
  event_id?: string;
  feedback?: number;
  confidence?: number;
};

type Conversation = {
  id: string;
  title: string;
  msgs: Msg[];
  createdAt: number;
};

const STATUS_MAP: Record<string, string> = {
  pending: "排队中",
  parsing: "解析中",
  ready: "已就绪",
  failed: "失败",
};

const LS_KEY = "multirag.conversations";
// 登录态（含 token）只放 sessionStorage：关闭标签页即清除，不在 localStorage 长期明文留存
const SS_USER = "multirag.user";

// ---------- PDF 高亮预览弹窗 ----------
// 知识图谱可视化：力导向布局（纯SVG，无第三方库）
function GraphView({ token }: { token: string }) {
  const [nodes, setNodes] = useState<any[]>([]);
  const [edges, setEdges] = useState<any[]>([]);
  const [pos, setPos] = useState<Record<string, { x: number; y: number }>>({});
  const [selected, setSelected] = useState<string | null>(null);

  useEffect(() => {
    fetch("/api/graph", { headers: { Authorization: `Bearer ${token}` } })
      .then((r) => r.json())
      .then((data) => {
        setNodes(data.nodes || []);
        setEdges(data.edges || []);
        // 圆形布局初始化
        const cx = 450, cy = 300, R = 220;
        const p: Record<string, { x: number; y: number }> = {};
        data.nodes?.forEach((n: any, i: number) => {
          const a = (2 * Math.PI * i) / Math.max(1, data.nodes.length);
          p[n.id] = { x: cx + R * Math.cos(a), y: cy + R * Math.sin(a) };
        });
        setPos(p);
        // 力导向迭代（简单弹簧模型）
        for (let iter = 0; iter < 60; iter++) {
          const force: Record<string, { x: number; y: number }> = {};
          for (const id in p) force[id] = { x: 0, y: 0 };
          // 斥力
          for (const a in p)
            for (const b in p) {
              if (a >= b) continue;
              const dx = p[a].x - p[b].x, dy = p[a].y - p[b].y;
              const d = Math.max(30, Math.sqrt(dx * dx + dy * dy));
              const f = 4000 / (d * d);
              force[a].x += (dx / d) * f; force[a].y += (dy / d) * f;
              force[b].x -= (dx / d) * f; force[b].y -= (dy / d) * f;
            }
          // 弹簧
          for (const e of data.edges || []) {
            const dx = p[e.target].x - p[e.source].x, dy = p[e.target].y - p[e.source].y;
            const d = Math.max(1, Math.sqrt(dx * dx + dy * dy));
            const f = (d - 120) * 0.05;
            force[e.source].x += (dx / d) * f; force[e.source].y += (dy / d) * f;
            force[e.target].x -= (dx / d) * f; force[e.target].y -= (dy / d) * f;
          }
          for (const id in p) {
            p[id].x += Math.max(-8, Math.min(8, force[id].x));
            p[id].y += Math.max(-8, Math.min(8, force[id].y));
          }
        }
        setPos({ ...p });
      })
      .catch(() => {});
  }, [token]);

  const maxDegree = Math.max(1, ...nodes.map((n) => n.degree || 1));

  return (
    <div style={{ padding: 20, height: "calc(100vh - 60px)", overflow: "auto" }}>
      <h2 style={{ marginBottom: 4 }}>🕸 知识图谱</h2>
      <p style={{ color: "#888", fontSize: 13, marginBottom: 16 }}>
        实体节点 {nodes.length} 个 · 关系 {edges.length} 条 · 点击节点查看关联
      </p>
      <svg width="900" height="600" style={{ background: "#0f1923", borderRadius: 8 }}>
        {edges.map((e, i) => {
          const a = pos[e.source], b = pos[e.target];
          if (!a || !b) return null;
          const active = selected && (e.source === selected || e.target === selected);
          return (
            <g key={i}>
              <line x1={a.x} y1={a.y} x2={b.x} y2={b.y}
                stroke={active ? "#ffd166" : "#3a4a5a"} strokeWidth={active ? 2 : 1} opacity={active ? 1 : 0.6} />
              <text x={(a.x + b.x) / 2} y={(a.y + b.y) / 2 - 4}
                fill={active ? "#ffd166" : "#7a8a9a"} fontSize={10} textAnchor="middle">
                {e.relation}
              </text>
            </g>
          );
        })}
        {nodes.map((n) => {
          const p = pos[n.id];
          if (!p) return null;
          const r = 8 + (n.degree / maxDegree) * 14;
          const active = selected === n.id;
          return (
            <g key={n.id} onClick={() => setSelected(active ? null : n.id)} style={{ cursor: "pointer" }}>
              <circle cx={p.x} cy={p.y} r={r}
                fill={active ? "#ffd166" : "#4ecdc4"} opacity={0.9} />
              <text x={p.x} y={p.y - r - 6} fill="#dfe6e9" fontSize={11} textAnchor="middle">
                {n.label}
              </text>
            </g>
          );
        })}
      </svg>
      {selected && (
        <div style={{ marginTop: 16, padding: 12, background: "#1a2634", borderRadius: 8 }}>
          <strong style={{ color: "#ffd166" }}>{selected}</strong> 的关联：
          <ul style={{ marginTop: 8, color: "#dfe6e9", fontSize: 13 }}>
            {edges.filter((e) => e.source === selected || e.target === selected).map((e, i) => (
              <li key={i}>
                {e.source === selected ? `${e.relation} → ${e.target}` : `${e.source} ← ${e.relation}`}
              </li>
            ))}
          </ul>
        </div>
      )}
    </div>
  );
}

function PdfPreview({ source, token, onClose }: { source: Source; token: string; onClose: () => void }) {
  const canvasRef = useRef<HTMLCanvasElement>(null);

  useEffect(() => {
    let cancelled = false;
    const pageNo = source.page_no || 1;
    const bbox = source.bbox; // "x1,y1,x2,y2" (72dpi 坐标系)

    async function render() {
      // 动态加载 pdf.js（3.x 用 legacy 路径，兼容老浏览器）
      const pdfjsLib = await import("pdfjs-dist/legacy/build/pdf");
      pdfjsLib.GlobalWorkerOptions.workerSrc = new URL(
        "pdfjs-dist/legacy/build/pdf.worker.min.js",
        import.meta.url
      ).toString();

      const resp = await fetch(`/api/documents/${source.doc_id}/file`, {
        headers: { Authorization: `Bearer ${token}` },
      });
      if (!resp.ok) return;
      const buf = await resp.arrayBuffer();
      const pdf = await pdfjsLib.getDocument({ data: buf }).promise;
      if (cancelled) return;
      const page = await pdf.getPage(pageNo);
      if (cancelled) return;

      const viewport = page.getViewport({ scale: 1.5 });
      const canvas = canvasRef.current;
      if (!canvas) return;
      canvas.width = viewport.width;
      canvas.height = viewport.height;
      const ctx = canvas.getContext("2d")!;
      await page.render({ canvasContext: ctx, viewport }).promise;

      // 叠加高亮框
      if (bbox) {
        const [x1, y1, x2, y2] = bbox.split(",").map(Number);
        // bbox 是 72dpi，viewport.scale=1.5，且 PDF 坐标系 y 轴朝上
        const scale = 1.5;
        const px = x1 * scale;
        const py = viewport.height - y2 * scale;
        const pw = (x2 - x1) * scale;
        const ph = (y2 - y1) * scale;
        ctx.strokeStyle = "#ef4444";
        ctx.lineWidth = 3;
        ctx.strokeRect(px, py, pw, ph);
        ctx.fillStyle = "rgba(239,68,68,0.15)";
        ctx.fillRect(px, py, pw, ph);
      }
    }
    render().catch((e) => console.error("PDF 渲染失败", e));
    return () => { cancelled = true; };
  }, [source, token]);

  return (
    <div onClick={onClose}
      style={{ position: "fixed", inset: 0, background: "rgba(0,0,0,.6)", display: "flex", alignItems: "center", justifyContent: "center", zIndex: 1000 }}>
      <div onClick={(e) => e.stopPropagation()}
        style={{ background: "#fff", padding: 16, borderRadius: 8, maxWidth: "90vw", maxHeight: "90vh", overflow: "auto" }}>
        <div style={{ display: "flex", justifyContent: "space-between", marginBottom: 8 }}>
          <b>{source.filename} · 第 {source.page_no || 1} 页</b>
          <span onClick={onClose} style={{ cursor: "pointer", color: "#888" }}>✕ 关闭</span>
        </div>
        <canvas ref={canvasRef} style={{ border: "1px solid #ddd" }} />
      </div>
    </div>
  );
}

function loadConversations(): Conversation[] {
  try {
    const raw = localStorage.getItem(LS_KEY);
    if (raw) return JSON.parse(raw);
  } catch {}
  return [];
}

function saveConversations(cs: Conversation[]) {
  try {
    localStorage.setItem(LS_KEY, JSON.stringify(cs));
  } catch {}
}

// 后端生成的会话 id 是 UUID（36 位）；本地新建会话用时间戳 id，尚未落库
const isServerConv = (id: string) => id.length > 20;

function newConv(): Conversation {
  return { id: Date.now().toString(), title: "新对话", msgs: [], createdAt: Date.now() };
}

// ---------- 登录页 ----------
function LoginPage({ onLogin }: { onLogin: (u: any) => void }) {
  const [username, setUsername] = useState("admin");
  const [password, setPassword] = useState("");
  const [err, setErr] = useState("");

  const submit = async () => {
    setErr("");
    const r = await fetch("/api/auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username, password }),
    });
    if (r.ok) {
      const u = await r.json();
      sessionStorage.setItem(SS_USER, JSON.stringify(u));
      onLogin(u);
    } else {
      setErr("用户名或密码错误");
    }
  };

  return (
    <div style={{ minHeight: "100vh", display: "flex", alignItems: "center", justifyContent: "center", background: "#f6f8fc" }}>
      <div style={{ background: "#fff", padding: 40, borderRadius: 14, boxShadow: "0 4px 20px rgba(0,0,0,.08)", width: 340 }}>
        <h2 style={{ marginBottom: 6 }}>Multi-RAG 知识库</h2>
        <p style={{ color: "#888", fontSize: 13, marginBottom: 24 }}>企业知识库问答系统 · 请登录</p>
        <input
          value={username}
          onChange={(e) => setUsername(e.target.value)}
          placeholder="用户名"
          style={{ width: "100%", padding: "10px 12px", marginBottom: 12, border: "1px solid #dfe6e9", borderRadius: 6 }}
        />
        <input
          type="password"
          value={password}
          onChange={(e) => setPassword(e.target.value)}
          onKeyDown={(e) => e.key === "Enter" && submit()}
          placeholder="密码"
          style={{ width: "100%", padding: "10px 12px", marginBottom: 12, border: "1px solid #dfe6e9", borderRadius: 6 }}
        />
        {err && <div style={{ color: "#dc2626", fontSize: 13, marginBottom: 8 }}>{err}</div>}
        <button onClick={submit} style={{ width: "100%", padding: "10px", background: "#2563eb", color: "#fff", border: "none", borderRadius: 6, cursor: "pointer" }}>
          登录
        </button>
        <div style={{ marginTop: 16, fontSize: 12, color: "#aaa" }}>
          测试账号：admin / hr / finance / rd（口令见 .env 的 SEED_*_PASSWORD）
        </div>
      </div>
    </div>
  );
}

export default function App() {
  const [user, setUser] = useState<any>(() => {
    try { return JSON.parse(sessionStorage.getItem(SS_USER) || "null"); } catch { return null; }
  });
  const [view, setView] = useState<"chat" | "admin" | "graph">("chat");
  const [convs, setConvs] = useState<Conversation[]>([]);
  const [currentId, setCurrentId] = useState<string | null>(null);
  const [input, setInput] = useState("");
  const [docs, setDocs] = useState<any[]>([]);
  const [busy, setBusy] = useState(false);
  const [preview, setPreview] = useState<Source | null>(null);
  const [depts, setDepts] = useState<any[]>([]);
  const [uploadDept, setUploadDept] = useState<string>("");
  const fileRef = useRef<HTMLInputElement>(null);
  const msgEndRef = useRef<HTMLDivElement>(null);

  const current = convs.find((c) => c.id === currentId);
  const msgs = current?.msgs ?? [];
  // 权限点由后端下发（登录响应与 /api/auth/me 同一套值），前端只按能力显示入口，
  // 不再自己判断 role === "admin"；老会话没有 perms 时按"只读"处理（不显示任何管理入口）
  const can = (perm: string) => Array.isArray(user?.perms) && user.perms.includes(perm);

  // 刷新页面后沿用的登录态可能是旧版本（没有 perms），拉一次 /api/auth/me 校准权限点；
  // 管理员改了角色也能在下一次刷新时生效，不必重新登录
  useEffect(() => {
    if (!user?.token) return;
    fetch("/api/auth/me", { headers: { Authorization: `Bearer ${user.token}` } })
      .then((r) => (r.ok ? r.json() : null))
      .then((me) => {
        if (!me) return;
        const next = { ...user, ...me };
        sessionStorage.setItem(SS_USER, JSON.stringify(next));
        setUser(next);
      })
      .catch(() => {});
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [user?.token]);

  // 会话现在存后端 PG 表（多设备同步），localStorage 仅作离线缓存
  useEffect(() => {
    if (!user) return;
    // 从后端拉会话列表
    fetch("/api/conversations", { headers: { Authorization: `Bearer ${user.token}` } })
      .then((r) => {
        if (r.status === 401) {
          // 会话已过期（后端有绝对有效期），回到登录页
          sessionStorage.removeItem(SS_USER);
          setUser(null);
          return [];
        }
        return r.ok ? r.json() : [];
      })
      .then((rows) => {
        if (rows && rows.length > 0) {
          const cs: Conversation[] = rows.map((r: any) => ({
            id: r.id,
            title: r.title,
            msgs: r.messages || [],
            createdAt: new Date(r.updated_at).getTime(),
          }));
          setConvs(cs);
          setCurrentId(cs[0].id);
        } else {
          const conv = newConv();
          setConvs([conv]);
          setCurrentId(conv.id);
        }
      });
    loadDocs();
  }, [user]);

  // 会话变化时防抖同步到后端
  useEffect(() => {
    if (!user || convs.length === 0) return;
    const t = setTimeout(() => {
      const c = convs.find((x) => x.id === currentId);
      if (!c) return;
      fetch("/api/conversations/sync", {
        method: "POST",
        headers: { "Content-Type": "application/json", Authorization: `Bearer ${user.token}` },
        body: JSON.stringify({ conv_id: isServerConv(c.id) ? c.id : null, title: c.title, messages: c.msgs }),
      }).catch(() => {});
    }, 1000);
    return () => clearTimeout(t);
  }, [convs, currentId, user]);

  useEffect(() => {
    const hasParsing = docs.some((d) => d.status === "parsing" || d.status === "pending");
    if (!hasParsing) return;
    const t = setInterval(loadDocs, 3000);
    return () => clearInterval(t);
  }, [docs]);

  useEffect(() => { msgEndRef.current?.scrollIntoView({ behavior: "smooth" }); }, [msgs]);

  const authHeaders = () => ({
    "Content-Type": "application/json",
    Authorization: `Bearer ${user.token}`,
  });

  const updateCurrentMsgs = (updater: (m: Msg[]) => Msg[]) => {
    setConvs((cs) => cs.map((c) => (c.id === currentId ? { ...c, msgs: updater(c.msgs) } : c)));
  };

  const loadDocs = async () => {
    const r = await fetch("/api/documents", { headers: { Authorization: `Bearer ${user.token}` } });
    if (r.ok) setDocs(await r.json());
  };

  const deleteDoc = async (docId: string, filename: string) => {
    if (!window.confirm(`确定删除「${filename}」吗？将同时删除其向量索引。`)) return;
    const r = await fetch(`/api/documents/${docId}`, { method: "DELETE", headers: { Authorization: `Bearer ${user.token}` } });
    if (r.ok) { loadDocs(); return; }
    // 403 可能是"公开文档仅管理员可删除"或"只能删本部门"，把后端原因直接告知
    const body = await r.json().catch(() => null);
    alert(body?.detail ? `删除失败：${body.detail}` : "删除失败，请稍后重试");
  };

  const ask = async () => {
    if (!input.trim() || busy) return;
    const q = input.trim();
    setInput("");
    setBusy(true);

    // 确保有当前会话
    let cid = currentId;
    if (!cid) {
      const conv = newConv();
      setConvs((cs) => (cs.length > 0 ? cs : [conv]));
      setCurrentId(conv.id);
      cid = conv.id;
    }

    updateCurrentMsgs((m) => [...m, { role: "user", text: q }]);
    updateCurrentMsgs((m) => [...m, { role: "bot", text: "" }]);

    try {
      const res = await fetch("/api/qa/ask", {
        method: "POST",
        headers: authHeaders(),
        body: JSON.stringify({ question: q }),
      });

      if (res.status === 401) {
        sessionStorage.removeItem(SS_USER);
        setUser(null);
        return;
      }

      const reader = res.body!.getReader();
      const decoder = new TextDecoder();
      let botText = "";
      let sources: Source[] = [];
      let eventId = "";
      let confidence = 0;

      let buffer = "";
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        const events = buffer.split("\n\n");
        buffer = events.pop() || "";
        for (const ev of events) {
          const lines = ev.split("\n");
          let event = "message";
          let data = "";
          for (const ln of lines) {
            if (ln.startsWith("event:")) event = ln.slice(6).trim();
            if (ln.startsWith("data:")) data += ln.slice(5).trim();
          }
          if (!data) continue;
          if (event === "sources") {
            sources = JSON.parse(data);
          } else if (event === "error") {
            // 后端在 LLM 失败时发 error 事件，避免前端只看到连接断掉
            try {
              const j = JSON.parse(data);
              if (j.event_id) eventId = j.event_id;
              botText = botText || `⚠️ ${j.message || "生成失败，请稍后重试"}`;
            } catch {}
          } else if (event === "done") {
            try {
              const j = JSON.parse(data);
              eventId = j.event_id;
              confidence = j.confidence ?? 0;
            } catch {}
          } else {
            try {
              const j = JSON.parse(data);
              if (j.token) botText += j.token;
            } catch {}
          }
          updateCurrentMsgs((m) => {
            const copy = [...m];
            copy[copy.length - 1] = { role: "bot", text: botText, sources, event_id: eventId, confidence };
            return copy;
          });
        }
      }
      setConvs((cs) => cs.map((c) => (c.id === currentId && c.title === "新对话" ? { ...c, title: q.slice(0, 24) } : c)));
    } catch (e) {
      updateCurrentMsgs((m) => {
        const copy = [...m];
        copy[copy.length - 1] = { role: "bot", text: "⚠️ 请求失败，请检查后端服务。" };
        return copy;
      });
    } finally {
      setBusy(false);
    }
  };

  const sendFeedback = async (eventId: string, feedback: number) => {
    if (!eventId) return;
    const r = await fetch("/api/qa/feedback", {
      method: "POST",
      headers: authHeaders(),
      body: JSON.stringify({ event_id: eventId, feedback }),
    });
    if (!r.ok && r.status !== 401) {
      // 列表接口失败时静默会让人以为按钮没用，这里明确提示
      alert("反馈提交失败，请稍后重试");
      return;
    }
    updateCurrentMsgs((m) => m.map((msg) => (msg.event_id === eventId ? { ...msg, feedback } : msg)));
  };

  const upload = async (f: File) => {
    // 有 dept:assign 权限（admin）可从下拉框选部门；其余角色由后端强制归到自己部门
    const deptId = can("dept:assign") ? uploadDept : null;
    const fd = new FormData();
    fd.append("file", f);
    if (deptId) fd.append("dept_id", deptId);
    const r = await fetch("/api/documents/upload", { method: "POST", body: fd, headers: { Authorization: `Bearer ${user.token}` } });
    if (r.ok) { loadDocs(); setTimeout(loadDocs, 2000); return; }
    // 413（超大小上限）/ 400（类型不支持）要把后端原因告诉用户，而不是笼统的"上传失败"
    const body = await r.json().catch(() => null);
    alert(body?.detail ? `上传失败：${body.detail}` : "上传失败");
  };

  const newChat = () => {
    const conv = newConv();
    setConvs((cs) => [conv, ...cs]);
    setCurrentId(conv.id);
  };

  const deleteConv = (id: string, title: string) => {
    if (!window.confirm(`删除会话「${title}」？（数据库审计记录仍保留）`)) return;
    // 先本地移除：同时让同步 effect 清理掉待触发的定时器，避免刚删的会话又被写回后端
    setConvs((cs) => {
      const next = cs.filter((c) => c.id !== id);
      if (currentId === id) setCurrentId(next[0]?.id ?? null);
      return next;
    });
    // 已落库的会话还要删掉后端记录，否则刷新后会重新拉回来
    if (isServerConv(id)) {
      fetch(`/api/conversations/${id}`, {
        method: "DELETE",
        headers: { Authorization: `Bearer ${user.token}` },
      })
        .then((r) => {
          if (!r.ok && r.status !== 401) alert("删除失败，请刷新后重试");
        })
        .catch(() => alert("删除失败，请刷新后重试"));
    }
  };

  const logout = () => {
    fetch("/api/auth/logout", { method: "POST", headers: { Authorization: `Bearer ${user.token}` } });
    sessionStorage.removeItem(SS_USER);
    setUser(null);
  };

  if (!user) return <LoginPage onLogin={setUser} />;

  return (
    <div className="app">
      <aside className="sidebar">
        <h2>Multi-RAG 知识库</h2>
        <div style={{ fontSize: 12, color: "#b2bec3", marginBottom: 8 }}>
          👤 {user.username} · {user.dept_name || "全部部门"}
          <span onClick={logout} style={{ marginLeft: 8, color: "#e57373", cursor: "pointer" }}>退出</span>
        </div>
        <button onClick={() => setView("chat")}>💬 问答</button>
        <button onClick={() => setView("graph")}>🕸 知识图谱</button>
        {can("audit:read") && (
          <button onClick={() => setView("admin")}>📊 管理后台</button>
        )}
        {can("doc:upload") && (
          <button onClick={() => fileRef.current?.click()}>📄 上传文档</button>
        )}
        {can("dept:assign") && (
          <select
            value={uploadDept}
            onChange={(e) => setUploadDept(e.target.value)}
            onClick={() => {
              if (depts.length === 0) {
                fetch("/api/documents/depts", { headers: { Authorization: `Bearer ${user.token}` } })
                  .then((r) => r.json())
                  .then(setDepts)
                  .catch(() => {});
              }
            }}
            style={{ width: "100%", padding: "6px", marginTop: 4, fontSize: 12, background: "#14202b", color: "#dfe6e9", border: "1px solid #2d3436", borderRadius: 4 }}
            title="选择文档归属部门（留空=公开）"
          >
            <option value="">公开（所有人可见）</option>
            {depts.map((d) => (
              <option key={d.dept_id} value={d.dept_id}>归部门：{d.name}</option>
            ))}
          </select>
        )}
        <button onClick={newChat}>🆕 新对话</button>
        <input ref={fileRef} type="file" hidden accept=".pdf,.docx,.xlsx,.pptx,.txt,.md"
          onChange={(e) => e.target.files?.[0] && upload(e.target.files[0])} />

        <div style={{ marginTop: 8 }}>
          <div style={{ fontSize: 12, color: "#888", marginBottom: 4 }}>会话（{convs.length}）</div>
          {convs.map((c) => (
            <div key={c.id} onClick={() => setCurrentId(c.id)}
              style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 6, padding: "6px 8px", borderRadius: 4, cursor: "pointer", background: c.id === currentId ? "#0984e3" : "transparent", color: c.id === currentId ? "#fff" : "#b2bec3", fontSize: 12 }}>
              <span style={{ flex: 1, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>{c.title}</span>
              <span onClick={(e) => { e.stopPropagation(); deleteConv(c.id, c.title); }}
                style={{ color: "#e57373", cursor: "pointer", fontSize: 12 }} title="删除会话">✕</span>
            </div>
          ))}
        </div>

        <div style={{ marginTop: 12 }}>
          <div style={{ fontSize: 12, color: "#888", marginBottom: 4 }}>文档库（{docs.length}）</div>
          {docs.length === 0 && <div style={{ fontSize: 12, color: "#aaa", padding: "8px 0" }}>暂无文档，请先上传</div>}
          {docs.map((d) => (
            <div key={d.doc_id} className="doc-item" style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 6 }}>
              <span style={{ flex: 1, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }} title={d.error ? `${d.filename}\n失败原因：${d.error}` : d.filename}>
                {d.filename} · {STATUS_MAP[d.status] || d.status}
                {d.status === "ready" && d.chunk_count > 0 && <span style={{ color: "#999" }}>({d.chunk_count}块)</span>}
                {d.status === "failed" && d.error && <span style={{ color: "#e57373" }} title={d.error}>（{d.error.slice(0, 24)}…）</span>}
              </span>
              {can("doc:delete") && (
                <button onClick={() => deleteDoc(d.doc_id, d.filename)}
                  style={{ background: "none", border: "none", color: "#e57373", cursor: "pointer", fontSize: 14, padding: 0 }} title="删除">✕</button>
              )}
            </div>
          ))}
        </div>
      </aside>

      {view === "chat" ? (
        <main className="main">
          <div className="chat-header">
            企业知识库问答
            <span style={{ fontSize: 12, color: "#888", fontWeight: "normal" }}>
              {docs.some((d) => d.status === "ready") ? `${docs.filter((d) => d.status === "ready").length} 份文档可用` : "知识库为空"}
            </span>
          </div>
          <div className="messages">
            {msgs.length === 0 && (
              <div style={{ textAlign: "center", color: "#aaa", marginTop: 80 }}>
                <div style={{ fontSize: 48 }}>📚</div>
                <p>上传文档后，在此输入问题开始问答</p>
              </div>
            )}
            {msgs.map((m, i) => (
              <div key={i} className={`msg ${m.role}`}>
                {m.text || "思考中…"}
                {m.role === "bot" && m.confidence !== undefined && m.text && (
                  <div style={{ fontSize: 12, color: m.confidence >= 0.3 ? "#0d9488" : "#d97706", marginTop: 4 }}>
                    置信度 {Math.round((m.confidence || 0) * 100)}%
                    {(m.confidence || 0) < 0.2 && <span style={{ color: "#d97706" }}>（资料可能不足）</span>}
                  </div>
                )}
                {m.sources && m.sources.length > 0 && (
                  <div className="sources">
                    {m.sources.map((s, j) => (
                      <span key={j} title={s.content}
                        onClick={() => {
                          // 只有 PDF 且有 doc_id 才弹高亮预览
                          if (s.doc_id && s.filename?.toLowerCase().endsWith(".pdf")) {
                            setPreview(s);
                          }
                        }}
                        style={{
                          cursor: s.doc_id && s.filename?.toLowerCase().endsWith(".pdf") ? "pointer" : "default",
                          color: "#2563eb",
                          textDecoration: "underline",
                          marginRight: 10,
                        }}>
                        [{j + 1}] {s.filename}{s.page_no ? ` p.${s.page_no}` : ""}
                        {s.doc_id && s.filename?.toLowerCase().endsWith(".pdf") ? " 📄" : ""}
                      </span>
                    ))}
                  </div>
                )}
                {m.role === "bot" && m.text && m.event_id && !busy && (
                  <div className="feedback">
                    {[
                      { value: 1, icon: "👍", label: "有帮助", bg: "#e8f5e9" },
                      { value: -1, icon: "👎", label: "没帮助", bg: "#ffebee" },
                    ].map((f) => {
                      const active = m.feedback === f.value;
                      return (
                        <button
                          key={f.value}
                          onClick={() => sendFeedback(m.event_id!, f.value)}
                          title={active ? `已标记：${f.label}` : f.label}
                          aria-pressed={active}
                          style={{
                            // emoji 不受 color 影响，只能用透明度/背景表示选中态
                            opacity: active ? 1 : 0.35,
                            background: active ? f.bg : "transparent",
                            border: active ? "1px solid #cfd8dc" : "1px solid transparent",
                            borderRadius: 6,
                            padding: "2px 6px",
                            cursor: "pointer",
                          }}>
                          {f.icon}
                        </button>
                      );
                    })}
                  </div>
                )}
              </div>
            ))}
            <div ref={msgEndRef} />
          </div>
          <div className="input-bar">
            <textarea value={input} onChange={(e) => setInput(e.target.value)}
              onKeyDown={(e) => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); ask(); } }}
              placeholder="输入你的问题…（Enter 发送，Shift+Enter 换行）" rows={2} disabled={busy} />
            <button onClick={ask} disabled={busy || !input.trim()}>{busy ? "生成中…" : "发送"}</button>
          </div>
        </main>
      ) : view === "graph" ? (
        <GraphView token={user.token} />
      ) : (
        <AdminPanel user={user} />
      )}

      {preview && <PdfPreview source={preview} token={user.token} onClose={() => setPreview(null)} />}
    </div>
  );
}

function AdminPanel({ user }: { user: any }) {
  const [health, setHealth] = useState<any>(null);
  const [logs, setLogs] = useState<any[]>([]);
  const [opLogs, setOpLogs] = useState<any[]>([]);

  useEffect(() => {
    const h = { Authorization: `Bearer ${user.token}` };
    fetch("/api/admin/health", { headers: h }).then((r) => r.json()).then(setHealth);
    fetch("/api/admin/audit", { headers: h }).then((r) => r.json()).then(setLogs);
    // 操作审计：登录/上传/删除/下载，含被拒绝的越权尝试
    fetch("/api/admin/audit-logs?limit=50", { headers: h }).then((r) => r.json()).then(setOpLogs);
  }, [user]);

  return (
    <main className="main admin">
      <h2 style={{ marginBottom: 16 }}>知识库健康度</h2>
      <div className="card">
        {health && (
          <>
            <div className="stat"><b>{health.total_docs}</b>文档总量</div>
            <div className="stat"><b>{health.ready_docs}</b>已就绪</div>
            <div className="stat"><b>{health.failed_docs}</b>解析失败</div>
            <div className="stat"><b>{health.expired_docs}</b>过期文档</div>
            <div className="stat"><b>{health.blind_docs}</b>零命中盲区</div>
            <div className="stat"><b>{health.bad_cases}</b>差评反馈</div>
            <div className="stat"><b>{health.coverage_rate}</b>覆盖率</div>
          </>
        )}
      </div>
      <h2 style={{ marginBottom: 16 }}>问答审计日志（{logs.length}）</h2>
      <div className="card">
        {logs.length === 0 && <div style={{ color: "#aaa" }}>暂无问答记录</div>}
        {logs.map((l) => (
          <div key={l.event_id} style={{ padding: "8px 0", borderBottom: "1px solid #eee" }}>
            <b>Q:</b> {l.question} <span style={{ color: "#999", fontSize: 12 }}>{l.created_at}</span>
            <br />
            <b>A:</b> {l.answer}
            {l.feedback !== null && l.feedback !== undefined && (
              <span style={{ color: l.feedback === 1 ? "green" : "red", marginLeft: 8 }}>{l.feedback === 1 ? "👍" : "👎"}</span>
            )}
          </div>
        ))}
      </div>
      <h2 style={{ marginBottom: 16 }}>操作审计（{opLogs.length}）</h2>
      <div className="card">
        {opLogs.length === 0 && <div style={{ color: "#aaa" }}>暂无操作记录</div>}
        {opLogs.map((l) => (
          <div key={l.id} style={{ padding: "6px 0", borderBottom: "1px solid #eee", fontSize: 13 }}>
            <span style={{ color: "#999", fontSize: 12 }}>{l.created_at}</span>
            <b style={{ margin: "0 6px" }}>{l.actor || "-"}</b>
            <code>{l.action}</code>
            <span style={{ marginLeft: 6, color: l.result === "success" ? "#2d7d46" : "#c0392b" }}>{l.result}</span>
            {l.target_id && <span style={{ color: "#666", marginLeft: 6 }}>{l.target_type}:{l.target_id.slice(0, 8)}</span>}
            {l.detail && <div style={{ color: "#888", fontSize: 12 }}>{l.detail}</div>}
          </div>
        ))}
      </div>
    </main>
  );
}
