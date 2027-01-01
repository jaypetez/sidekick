// Chat page — htmx posts the form and appends the reply; this clears the
// input, scrolls, and reports failures (htmx ignores error responses).
//
// Listeners rather than hx-on attributes: htmx compiles those with
// `new Function`, which the dashboard's CSP blocks.

const form = document.querySelector(".chat-form");
const messages = document.getElementById("messages");
const status = document.getElementById("chat-status");

function setError(text) {
  status.dataset.kind = text ? "error" : "";
  status.textContent = text;
}

function errorText(xhr) {
  if (xhr.status === 429) {
    try {
      const { message } = JSON.parse(xhr.responseText);
      if (message) return message;
    } catch {
      // Not our JSON (e.g. a proxy's own 429 page).
    }
    return "You're sending messages too quickly. Please slow down and try again.";
  }
  if (xhr.status === 401 || xhr.status === 403) {
    return "Message not sent: your session has expired. Copy your message, then reload the page.";
  }
  return `Message not sent: the server returned an error (${xhr.status}). Please try again.`;
}

form.addEventListener("htmx:beforeRequest", () => setError(""));

form.addEventListener("htmx:afterRequest", (event) => {
  const { successful, xhr, requestConfig } = event.detail;
  if (successful) {
    messages.querySelector(".chat-empty")?.remove();
    // Keep anything typed while the reply was on its way.
    const input = form.elements["message"];
    if (input.value === requestConfig.parameters.message) input.value = "";
    messages.scrollTop = messages.scrollHeight;
  } else if (xhr.status) {
    setError(errorText(xhr));
  } else {
    setError("Message not sent: could not reach Sidekick. Check the connection and try again.");
  }
});
