(function () {
  if (typeof io === "undefined") return;
  const socket = io();

  function showAlert(kind, message) {
    const container = document.getElementById("realtimeAlerts");
    if (!container) return;

    const bsKind = ["success", "warning", "danger", "info"].includes(kind) ? kind : "info";

    const el = document.createElement("div");
    el.className = `alert alert-${bsKind} alert-dismissible fade show shadow-sm`;
    el.role = "alert";
    el.innerHTML = `
      <strong>Notification:</strong> ${message}
      <button type="button" class="btn-close" data-bs-dismiss="alert"></button>
    `;
    container.prepend(el);

    setTimeout(() => {
      try { el.remove(); } catch (e) {}
    }, 8000);
  }

  socket.on("notify", (payload) => {
    if (!payload) return;
    showAlert(payload.kind || "info", payload.message || "New update");
  });
})();