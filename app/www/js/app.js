/* === UPS Watchdog Dashboard JS === */

const API = {
    status: '/api/status',
    config: '/api/config',
    targets: '/api/targets',
    logs: '/api/logs',
    cancel: '/api/countdown/cancel',
};

// --- Toast ---
function createToastContainer() {
    let c = document.querySelector('.toast-container');
    if (!c) {
        c = document.createElement('div');
        c.className = 'toast-container';
        document.body.appendChild(c);
    }
    return c;
}

function toast(msg, type = 'success', duration = 3000) {
    const container = createToastContainer();
    const el = document.createElement('div');
    el.className = `toast ${type}`;
    el.textContent = msg;
    container.appendChild(el);
    setTimeout(() => {
        el.style.opacity = '0';
        el.style.transform = 'translateX(20px)';
        el.style.transition = 'all 0.3s';
        setTimeout(() => el.remove(), 300);
    }, duration);
}

// --- API helpers ---
async function apiGet(url) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 3000);
    try {
        const res = await fetch(url, {signal: controller.signal});
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        return await res.json();
    } finally {
        clearTimeout(timer);
    }
}

async function apiPost(url, body = {}) {
    const res = await fetch(url, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
    return data;
}

async function apiPut(url, body = {}) {
    const res = await fetch(url, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
    return data;
}

async function apiDelete(url) {
    const res = await fetch(url, { method: 'DELETE' });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
    return data;
}

// --- Status ---
const byId = id => document.getElementById(id);
let revision = null;
let dirty = false;
let loading = false;
let countdownId = null;

function notice(message) {
    byId('notice').hidden = !message;
    byId('notice').textContent = message || '';
}

async function refreshStatus(force = false) {
    if (loading) return;
    loading = true;
    try {
        const status = await apiGet(API.status);
        updateStatusBar(status);
        const current = [status.started_at, status.config_revision].join('/');
        if (force || revision !== current) {
            const cfg = await apiGet(API.config);
            renderTargets(cfg.targets);
            if (!dirty) populateConfigForm(cfg);
            revision = current;
        }
        updateTargetStatuses(status);
    } catch (e) {
        notice('刷新失败，显示的数据可能已过期。' + e.message);
    } finally {
        loading = false;
    }
}

function updateStatusBar(status) {
    const indicator = byId('powerIndicator');
    const level = {
        ONLINE: 'ok', SUSPECT: 'warn', COUNTDOWN: 'danger',
        SHUTTING_DOWN: 'danger', SHUTDOWN_FAILED: 'danger', STOPPED: 'warn',
    }[status.state];
    indicator.className = 'status-indicator ' + level;
    byId('state').textContent = status.state;
    indicator.querySelector('.label').textContent = status.message;
    byId('statChecks').textContent = '检测 ' + status.total_checks;
    byId('statFails').textContent = '失败 ' + status.total_fails;
    byId('statConsec').textContent = '连续 ' + status.consecutive_fails;
    byId('statLastCheck').textContent = '最后检测 ' + (status.last_check || '—');
    byId('version').textContent = 'v' + status.version;
    const warning = status.running ? '配置未生效，沿用上次有效配置。' : '监控未启动。';
    notice(status.config_error ? warning + status.config_error : '');

    countdownId = status.countdown_id;
    byId('countdown').hidden = status.state !== 'COUNTDOWN';
    byId('seconds').textContent = status.countdown_remaining;
    byId('countdownHint').textContent = status.manual
        ? '手动关机请求。取消后将继续监控。'
        : '检测到恢复时将自动取消。手动取消会重新累计失败次数。';
}

async function cancelCountdown() {
    if (!countdownId) return;
    byId('btnCancel').disabled = true;
    try {
        const reply = await apiPost(API.cancel, {countdown_id: countdownId});
        toast(reply.message);
    } catch (e) {
        toast(e.message, 'error');
    } finally {
        await refreshStatus();
        byId('btnCancel').disabled = false;
    }
}

// --- Targets ---
function updateTargetStatuses(status) {
    const targets = new Map(status.targets.map(t => [t.ip, t]));
    document.querySelectorAll('.target-item').forEach(item => {
        const info = targets.get(item.dataset.ip);
        const disabled = item.classList.contains('disabled');
        const known = info && info.success !== null;
        const level = !known ? 'unknown' : info.success ? 'online' : 'offline';
        const label = disabled ? '已禁用' : !known ? (info?.error ? '检测异常' : '待检测')
            : info.success ? '在线' : '离线';
        const rtt = info?.rtt == null ? '—' : info.rtt + ' ms';
        item.querySelector('.target-status').className = 'target-status ' + level;
        item.querySelector('.target-metrics').textContent = disabled ? label :
            `${label} · RTT ${rtt} · 连续失败 ${info?.consecutive_fails ?? 0} 次`;
        item.querySelector('.target-check').textContent =
            [info?.checked_at, info?.error].filter(Boolean).join(' · ');
    });
}

function renderTargets(targets) {
    const container = byId('targetList');
    container.replaceChildren();
    if (!targets.length) {
        const empty = document.createElement('div');
        empty.className = 'empty-state';
        empty.textContent = '暂无监控目标，点击上方「添加」按钮';
        container.append(empty);
    }
    for (const t of targets) {
        const row = byId('targetTemplate').content.firstElementChild.cloneNode(true);
        row.dataset.ip = t.ip;
        row.classList.toggle('disabled', !t.enabled);
        row.querySelector('.target-name').textContent = t.name;
        row.querySelector('.target-ip').textContent = t.ip;
        row.querySelector('.toggle').textContent = t.enabled ? '禁用' : '启用';
        row.querySelector('.test').addEventListener('click', () => pingTest(t.ip));
        row.querySelector('.toggle').addEventListener('click', () => toggleTarget(t.ip));
        row.querySelector('.delete').addEventListener('click', () => deleteTarget(t.ip));
        container.append(row);
    }
}

// --- Config Form ---
function populateConfigForm(cfg) {
    document.getElementById('pingInterval').value = cfg.ping_interval || 10;
    document.getElementById('pingTimeout').value = cfg.ping_timeout || 3;
    document.getElementById('failThreshold').value = cfg.failure_threshold || 6;
    document.getElementById('shutdownDelay').value = cfg.shutdown_delay ?? 30;
    document.getElementById('allMustFail').checked = cfg.all_must_fail !== false;
}

// --- Logs ---
async function refreshLogs() {
    try {
        const data = await apiGet(`${API.logs}?lines=500`);
        const viewer = document.getElementById('logViewer');
        const autoScroll = document.getElementById('autoScroll').checked;
        const lines = data.lines || [];
        viewer.textContent = lines.join('\n') || '暂无日志';

        // 必须在 DOM 更新后再设置滚动位置
        if (autoScroll) {
            requestAnimationFrame(() => {
                viewer.scrollTop = viewer.scrollHeight;
            });
        }
    } catch (e) {
        console.error('获取日志失败:', e);
    }
}

// --- Actions ---
async function addTarget(ip, name) {
    try {
        await apiPost(API.targets, { ip, name });
        toast(`已添加 ${ip}`);
        await refreshStatus(true);
        closeModal();
    } catch (e) {
        toast(e.message, 'error');
    }
}

async function deleteTarget(ip) {
    if (!confirm(`确定要删除监控目标 ${ip} 吗？`)) return;
    try {
        await apiDelete(`${API.targets}/${ip}`);
        toast(`已删除 ${ip}`);
        await refreshStatus(true);
    } catch (e) {
        toast(e.message, 'error');
    }
}

async function toggleTarget(ip) {
    try {
        const data = await apiPost(`${API.targets}/${ip}/toggle`);
        toast(data.message);
        await refreshStatus(true);
    } catch (e) {
        toast(e.message, 'error');
    }
}

async function pingTest(ip) {
    toast(`正在 Ping ${ip}...`, 'warning', 2000);
    try {
        const data = await apiPost(`${API.targets}/${ip}/ping`);
        if (data.ok) {
            toast(`Ping ${ip} 成功`, 'success');
        } else {
            toast(`Ping ${ip} 失败: ${data.error || '不可达'}`, 'error');
        }
    } catch (e) {
        toast(`Ping 测试异常: ${e.message}`, 'error');
    }
}

async function saveConfig() {
    const cfg = {
        ping_interval: byId('pingInterval').valueAsNumber,
        ping_timeout: byId('pingTimeout').valueAsNumber,
        failure_threshold: byId('failThreshold').valueAsNumber,
        shutdown_delay: byId('shutdownDelay').valueAsNumber,
        all_must_fail: byId('allMustFail').checked,
    };
    try {
        await apiPut(API.config, cfg);
        toast('设置已保存');
        dirty = false;
        await refreshStatus(true);
    } catch (e) {
        toast(e.message, 'error');
    }
}

async function clearLogs() {
    if (!confirm('确定要清空所有日志吗？')) return;
    try {
        await apiPost(`${API.logs}/clear`);
        toast('日志已清空');
        await refreshLogs();
    } catch (e) {
        toast(e.message, 'error');
    }
}

// --- Modal ---
function openModal() {
    document.getElementById('modalAddTarget').classList.add('active');
    document.getElementById('targetIp').focus();
}

function closeModal() {
    document.getElementById('modalAddTarget').classList.remove('active');
    document.getElementById('addTargetForm').reset();
}

// --- Init ---
document.addEventListener('DOMContentLoaded', () => {
    byId('btnCancel').addEventListener('click', cancelCountdown);
    byId('configForm').addEventListener('input', () => { dirty = true; });

    // 按钮事件
    document.getElementById('btnAddTarget').addEventListener('click', openModal);
    document.getElementById('btnRefresh').addEventListener('click', () => {
        refreshStatus(true);
        refreshLogs();
    });
    document.getElementById('btnClearLog').addEventListener('click', clearLogs);

    // Modal 事件
    document.querySelector('.modal-overlay').addEventListener('click', closeModal);
    document.querySelector('.modal-close').addEventListener('click', closeModal);
    document.querySelector('.modal-cancel-btn').addEventListener('click', closeModal);

    // 表单提交
    document.getElementById('addTargetForm').addEventListener('submit', (e) => {
        e.preventDefault();
        const ip = document.getElementById('targetIp').value.trim();
        const name = document.getElementById('targetName').value.trim() || ip;
        if (ip) addTarget(ip, name);
    });

    document.getElementById('configForm').addEventListener('submit', (e) => {
        e.preventDefault();
        saveConfig();
    });

    // 键盘事件
    document.addEventListener('keydown', (e) => {
        if (e.key === 'Escape') closeModal();
    });

    // 初始加载
    refreshStatus();
    refreshLogs();

    // 定时刷新
    setInterval(refreshStatus, 1000);
    setInterval(refreshLogs, 8000);
});
