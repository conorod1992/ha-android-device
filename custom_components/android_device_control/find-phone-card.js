// Bundled Home Assistant dashboard module. No external dependencies.
const TYPE = "android-device-control-find-phone";
const DOMAIN = "android_device_control";
const css = `
  :host {display:block;color:var(--primary-text-color);font:inherit}
  ha-card {padding:18px;display:block}
  h2 {margin:0 0 16px;font-size:21px;font-weight:550;display:flex;gap:10px;align-items:center;overflow-wrap:anywhere}
  ha-icon {color:var(--primary-color);flex:none}
  .hint,small {display:block;font-size:13px;font-weight:400;color:var(--secondary-text-color);line-height:1.5}
  .phones,.editor {display:grid;gap:10px}
  .row {display:flex;align-items:center;gap:12px;padding:13px;border:1px solid var(--divider-color);
    border-radius:14px;font-weight:500;cursor:pointer}
  .row:has(input:checked) {background:color-mix(in srgb,var(--primary-color) 9%,transparent);border-color:var(--primary-color)}
  .row:has(input:disabled) {opacity:.6;cursor:default}
  input {accent-color:var(--primary-color);font:inherit}
  input:not([type=text]) {margin:0 2px 0 auto;width:19px;height:19px;flex:none}
  input[type=text] {display:block;box-sizing:border-box;width:100%;margin-top:5px;padding:10px 12px;
    color:inherit;background:var(--secondary-background-color);border:1px solid var(--divider-color);border-radius:8px}
  span {overflow-wrap:anywhere}
  .active {color:var(--primary-color);font-weight:600;font-size:13px}
  .actions {display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-top:18px}
  button {font:inherit;font-weight:550;display:flex;align-items:center;justify-content:center;gap:7px;
    background:var(--primary-color);color:var(--text-primary-color,white);border:0;border-radius:24px;
    cursor:pointer;min-height:46px}
  button:last-child {color:var(--primary-text-color);background:var(--secondary-background-color)}
  button ha-icon {color:inherit;--mdc-icon-size:20px}
  button:disabled {opacity:.5;cursor:default}
  [role=status]:not(:empty) {margin-top:14px;color:var(--secondary-text-color)}
  .option {display:flex;align-items:center;gap:12px;padding:4px 0}
  .phones input[type=text] {margin:0 0 4px}
  [hidden] {display:none!important}
`;

function phoneName(hass, id, aliases = {}) {
  const d = hass.devices[id];
  return aliases?.[id]?.trim() || d?.name_by_user || d?.name || "Missing phone";
}

function phoneRow(name, checked, type, change) {
  const row = document.createElement("label");
  row.className = "row";
  row.innerHTML =
    '<ha-icon icon="mdi:cellphone"></ha-icon><span><span class="name"></span><small></small><span class="active"></span></span><input>';
  row.querySelector(".name").textContent = name;
  const input = row.querySelector("input");
  input.type = type;
  input.name = "phone";
  input.checked = checked;
  input.onchange = () => change(input.checked);
  return row;
}

// HA can replace both the element registry and HTMLElement during startup.
// Define the classes against the final versions, even on a cold dashboard load.
customElements.whenDefined("home-assistant").then(() => {
  if (customElements.get(TYPE)) return;

  class FindPhoneEditor extends HTMLElement {
    constructor() {
      super();
      this.attachShadow({ mode: "open" });
      this.shadowRoot.innerHTML = `<style>${css}</style><div class="editor">
        <label>Card title<input type="text" name="title" placeholder="Find phone"></label>
        <strong>Phones</strong>
        <div class="hint">Select Android phones and give them optional nicknames.</div>
        <div class="phones">Checking Mobile App devices…</div>
        <label class="option">Use flashlight<input type="checkbox" name="flashlight"></label>
        <small class="torch">The phone will be asked to turn the light off afterwards, even if it was already on.</small>
        <label class="option">Speak instead of ringing<input type="checkbox" name="speech"></label>
        <label class="speech">Spoken message<input type="text" name="message" placeholder="Finding phone"></label>
        <label class="option">Show battery and last update<input type="checkbox" name="show_details"></label>
      </div>`;
      this.fields = this.shadowRoot.querySelectorAll(".editor > label input");
      for (const field of this.fields) {
        field.oninput = () => {
          this.change({
            [field.name]: field.type === "checkbox" ? field.checked : field.value,
          });
          this.visibility();
        };
      }
    }

    visibility() {
      this.shadowRoot.querySelector(".speech").hidden = !this.config.speech;
      this.shadowRoot.querySelector(".torch").hidden = !this.config.flashlight;
    }

    setConfig(config) {
      const old = this.config;
      this.config = config;
      for (const field of this.fields) {
        if (field.type === "checkbox")
          field.checked = config[field.name] ?? field.name === "show_details";
        else if (this.shadowRoot.activeElement !== field)
          field.value = config[field.name] || "";
      }
      this.visibility();
      if (
        JSON.stringify([old?.devices, old?.nicknames]) !==
        JSON.stringify([config.devices, config.nicknames])
      )
        this.draw();
    }

    set hass(hass) {
      const changed = this.h?.devices !== hass.devices;
      this.h = hass;
      if (changed) this.discover();
    }

    async discover() {
      const request = (this.request = Symbol());
      const candidates = Object.values(this.h.devices).filter(
        (d) =>
          !d.disabled_by &&
          d.identifiers?.some(([domain]) => domain === "mobile_app"),
      );
      const supported = await Promise.all(
        candidates.map(async ({ id }) => {
          try {
            const { response } = await this.h.callWS({
              type: "call_service",
              domain: DOMAIN,
              service: "check_device",
              service_data: { device_id: id },
              return_response: true,
            });
            return (
              response.metadata.os_name?.toLowerCase() === "android" &&
              !response.metadata.wear_os
            );
          } catch {
            return false;
          }
        }),
      );
      if (request !== this.request) return;
      this.available = candidates.filter((_, i) => supported[i]).map((d) => d.id);
      this.draw();
    }

    change(patch) {
      this.config = { ...this.config, ...patch };
      this.dispatchEvent(
        new CustomEvent("config-changed", {
          detail: { config: this.config },
          bubbles: true,
          composed: true,
        }),
      );
    }

    draw() {
      if (!this.config || !this.available) return;
      const list = this.shadowRoot.querySelector(".phones");
      const chosen = this.config.devices || [];
      const ids = [...new Set([...this.available, ...chosen])];
      list.replaceChildren();
      if (!ids.length)
        list.textContent =
          "No Android phones found. Check Mobile App and Android Device Control.";
      for (const id of ids) {
        const name = phoneName(this.h, id);
        const row = phoneRow(name, chosen.includes(id), "checkbox", (checked) => {
          const devices = checked
            ? [...chosen, id]
            : chosen.filter((x) => x !== id);
          const nicknames = { ...this.config.nicknames };
          if (!checked) delete nicknames[id];
          this.change({ devices, nicknames });
          this.draw();
        });
        if (!this.available.includes(id))
          row.querySelector("small").textContent = "Unavailable";
        else if (ids.some((x) => x !== id && phoneName(this.h, x) === name))
          row.querySelector("small").textContent = id;
        list.append(row);
        if (!chosen.includes(id)) continue;
        const nickname = document.createElement("input");
        nickname.type = "text";
        nickname.placeholder = "Nickname for " + name;
        nickname.setAttribute("aria-label", nickname.placeholder);
        nickname.value = this.config.nicknames?.[id] || "";
        nickname.oninput = () =>
          this.change({
            nicknames: { ...this.config.nicknames, [id]: nickname.value },
          });
        list.append(nickname);
      }
    }
  }

  class FindPhoneCard extends HTMLElement {
    static getConfigElement() {
      return document.createElement(TYPE + "-editor");
    }
    static getStubConfig() {
      return { devices: [] };
    }
    getGridOptions() {
      return { columns: 12, min_columns: 6, rows: "auto" };
    }
    getCardSize() {
      return 3 + this.ids.length;
    }

    constructor() {
      super();
      this.ids = [];
      this.rows = new Map();
      this.subscriptions = new Map();
      this.attachShadow({ mode: "open" });
      this.shadowRoot.innerHTML = `<style>${css}</style><ha-card>
        <h2><ha-icon icon="mdi:cellphone-marker"></ha-icon><span></span></h2>
        <div class="phones"></div>
        <div class="actions">
          <button><ha-icon icon="mdi:bell-ring-outline"></ha-icon>Ring</button>
          <button><ha-icon icon="mdi:bell-off-outline"></ha-icon>Stop</button>
        </div>
        <div role="status"></div>
      </ha-card>`;
      this.status = this.shadowRoot.querySelector("[role=status]");
      this.buttons = this.shadowRoot.querySelectorAll("button");
      this.buttons.forEach((b, i) => (b.onclick = () => this.send(i === 0)));
    }

    setConfig(config) {
      if (
        config.nicknames != null &&
        (typeof config.nicknames !== "object" || Array.isArray(config.nicknames))
      )
        throw Error("Use a mapping of device IDs to nicknames.");
      if (
        !Array.isArray(config.devices) ||
        config.devices.some((id) => typeof id !== "string" || !id.trim())
      )
        throw Error("Choose phones in the card editor.");
      for (const key of ["flashlight", "speech", "show_details"]) {
        if (key in config && typeof config[key] !== "boolean")
          throw Error(key + " must be true or false");
      }
      if (
        [
          config.title,
          config.message,
          ...Object.values(config.nicknames || {}),
        ].some((v) => v != null && typeof v !== "string")
      )
        throw Error("Use text for the title, nicknames and speech message.");
      this.config = config;
      this.ids = [...new Set(config.devices)];
      if (!this.ids.includes(this.selected)) this.selected = this.ids[0];
      this.status.textContent = "";
      this.shadowRoot.querySelector("h2 span").textContent =
        config.title?.trim() || "Find phone";
      this.buttons[0].lastChild.textContent = config.speech ? "Speak" : "Ring";
      this.buttons[0]
        .querySelector("ha-icon")
        .setAttribute(
          "icon",
          config.speech ? "mdi:bullhorn-outline" : "mdi:bell-ring-outline",
        );
      this.build();
    }

    set hass(hass) {
      const old = this.h;
      this.h = hass;
      if (old?.connection !== hass.connection) this.unsubscribe();
      if (
        old?.devices !== hass.devices ||
        old?.entities !== hass.entities ||
        old?.connection !== hass.connection
      )
        this.build();
      else this.updateDetails();
    }

    connectedCallback() {
      this.subscribe();
    }
    disconnectedCallback() {
      this.unsubscribe();
      this.sync();
    }

    unsubscribe() {
      for (const sub of this.subscriptions.values()) sub.cancel?.();
      this.subscriptions.clear();
    }

    subscribe() {
      if (!this.isConnected || !this.h) return;
      for (const [id, sub] of this.subscriptions) {
        if (!this.ids.includes(id)) {
          this.subscriptions.delete(id);
          sub.cancel?.();
        }
      }
      for (const id of this.ids) {
        if (this.subscriptions.has(id)) continue;
        const sub = {};
        this.subscriptions.set(id, sub);
        this.h.connection
          .subscribeMessage(
            (active) => {
              if (this.subscriptions.get(id) !== sub) return;
              sub.active = active;
              this.sync();
            },
            { type: DOMAIN + "/find_phone_status", device_id: id },
          )
          .then((cancel) => {
            if (this.subscriptions.get(id) !== sub) cancel();
            else sub.cancel = cancel;
          })
          .catch(() => {
            if (this.subscriptions.get(id) !== sub) return;
            sub.error = true;
            this.sync();
          });
      }
    }

    name(id) {
      const get = (key) => phoneName(this.h, key, this.config.nicknames);
      const name = get(id);
      return this.ids.some((x) => x !== id && get(x) === name)
        ? name + " · " + id.slice(-6)
        : name;
    }

    build() {
      if (!this.h || !this.config) return;
      const list = this.shadowRoot.querySelector(".phones");
      list.replaceChildren();
      this.rows.clear();
      if (!this.ids.length)
        list.textContent = "Choose phones in the card editor.";
      for (const id of this.ids) {
        const row = phoneRow(this.name(id), id === this.selected, "radio", () => {
          this.selected = id;
          this.status.textContent = "";
          this.sync();
        });
        const dev = this.h.devices[id];
        row.querySelector("input").disabled = !dev || !!dev.disabled_by;
        this.rows.set(id, { row, entities: [] });
        list.append(row);
      }
      // Read only state already visible to this dashboard user. Never infer
      // ownership from a sensor's editable name or an entity ID prefix.
      if (this.config.show_details !== false) {
        for (const entity of Object.values(this.h.entities || {})) {
          if (
            entity.platform === "mobile_app" &&
            /^(sensor|binary_sensor|device_tracker)\./.test(entity.entity_id)
          )
            this.rows.get(entity.device_id)?.entities.push(entity.entity_id);
        }
      }
      this.updateDetails();
      this.subscribe();
      this.sync();
    }

    updateDetails() {
      for (const item of this.rows.values()) {
        const { row, entities } = item;
        let battery, latest;
        for (const key of entities) {
          const s = this.h.states[key];
          if (!s || ["unknown", "unavailable"].includes(s.state)) continue;
          if (
            s.attributes.device_class === "battery" &&
            s.attributes.unit_of_measurement === "%" &&
            s.state.trim() &&
            +s.state >= 0 &&
            +s.state <= 100
          )
            battery = Math.round(+s.state);
          if (s.last_updated && (!latest || s.last_updated > latest))
            latest = s.last_updated;
        }
        const signature = [battery, latest].join("/");
        if (signature === item.signature) continue;
        item.signature = signature;
        const detail = row.querySelector("small");
        detail.textContent = battery == null ? "" : "Battery " + battery + "%";
        if (latest) {
          const relative = document.createElement("ha-relative-time");
          relative.hass = this.h;
          relative.datetime = latest;
          detail.append((battery == null ? "" : " · ") + "Updated ", relative);
        }
      }
    }

    sync() {
      for (const [id, { row }] of this.rows) {
        const sub = this.subscriptions.get(id);
        const disabled = row.querySelector("input").disabled;
        row.querySelector(".active").textContent = disabled
          ? "Unavailable"
          : sub?.active
            ? "Ringing requested"
            : sub?.error
              ? "Status unavailable"
              : "";
        row
          .querySelector("ha-icon")
          .setAttribute(
            "icon",
            sub?.active ? "mdi:cellphone-sound" : "mdi:cellphone",
          );
      }
      const selected = this.rows.get(this.selected);
      const disabled =
        this.busy || !selected || selected.row.querySelector("input").disabled;
      this.buttons[0].disabled =
        !!disabled || !!this.subscriptions.get(this.selected)?.active;
      this.buttons[1].disabled = !!disabled;
    }

    async send(start) {
      const id = this.selected;
      if (this.busy || !this.ids.includes(id) || !this.h.devices[id]) return;
      const config = this.config;
      const name = this.name(id);
      const data = { device_id: id };
      if (start && config.flashlight) {
        data.flashlight = true;
        data.turn_off_flashlight = true;
      }
      if (start && config.speech) {
        data.sound_mode = "tts";
        data.message = config.message?.trim() || "Finding phone";
      }
      this.busy = true;
      this.sync();
      this.status.textContent = "";
      try {
        await this.h.callService(
          DOMAIN,
          start ? "find_phone" : "stop_find_phone",
          data,
        );
      } catch (e) {
        this.status.textContent =
          name + " — " + (e.message || "Could not send request.");
      } finally {
        this.busy = false;
        this.sync();
      }
    }
  }

  customElements.define(TYPE + "-editor", FindPhoneEditor);
  customElements.define(TYPE, FindPhoneCard);
  window.customCards = window.customCards || [];
  window.customCards.push({
    type: TYPE,
    name: "Find phone",
    description:
      "Ring or stop selected Android phones with Android Device Control.",
  });
});
