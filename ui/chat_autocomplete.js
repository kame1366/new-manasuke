commands => {
    // The chat input remains a native Streamlit widget. Only its draft text is edited here.
    window.manasukeCommandAutocomplete?.dispose();
    const controller = new AbortController();
    const { signal } = controller;
    const selector = '.st-key-manasuke-chat-composer textarea[data-testid="stChatInputTextArea"]';
    const popup = document.createElement("div");
    popup.id = "manasuke-command-suggestions";
    popup.setAttribute("role", "listbox");
    popup.setAttribute("aria-label", "コマンド候補");

    let input = null;
    let matches = [];
    let selectedIndex = 0;

    function close() {
        if (input) {
            input.removeAttribute("aria-activedescendant");
            input.removeAttribute("aria-controls");
            input.removeAttribute("aria-autocomplete");
            input.removeAttribute("aria-expanded");
        }
        popup.remove();
        input = null;
        matches = [];
    }

    function isChatInput(target) {
        return target instanceof HTMLTextAreaElement && target.matches(selector) && !target.disabled;
    }

    function position() {
        if (!input) return;
        if (!input.isConnected || input.disabled || input.closest('section[aria-expanded="false"]')) {
            close();
            return;
        }
        const rect = input.closest('[data-testid="stChatInput"]')?.getBoundingClientRect()
            ?? input.getBoundingClientRect();
        if (rect.width === 0 || rect.height === 0 || rect.top < 12) {
            close();
            return;
        }
        popup.style.left = `${rect.left}px`;
        popup.style.bottom = `${window.innerHeight - rect.top + 6}px`;
        popup.style.width = `${rect.width}px`;
        popup.style.maxHeight = `${Math.min(240, rect.top - 12)}px`;
    }

    function highlight(index) {
        selectedIndex = (index + matches.length) % matches.length;
        for (const [i, option] of Array.from(popup.children).entries()) {
            option.setAttribute("aria-selected", String(i === selectedIndex));
        }
        const option = popup.children[selectedIndex];
        input.setAttribute("aria-activedescendant", option.id);
        option.scrollIntoView({ block: "nearest" });
    }

    function fill(index) {
        if (!input || !matches[index]) return;
        const target = input;
        const value = matches[index].value;
        close();
        // Use the native setter so React receives a regular input change event.
        const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value").set;
        setter.call(target, value);
        target.dispatchEvent(new Event("input", { bubbles: true }));
        target.focus();
        target.setSelectionRange(value.length, value.length);
    }

    function show(target) {
        const query = target.value.normalize("NFKC").toLowerCase();
        const options = /^\/\S*$/.test(query)
            ? commands.filter(command => command.name.startsWith(query) && command.name !== query)
            : [];
        if (!options.length) {
            close();
            return;
        }
        if (input && input !== target) close();
        input = target;
        matches = options;
        popup.replaceChildren();
        for (const [index, command] of matches.entries()) {
            const option = document.createElement("button");
            option.type = "button";
            option.tabIndex = -1;
            option.id = `manasuke-command-${index}`;
            option.setAttribute("role", "option");
            const name = document.createElement("span");
            name.className = "manasuke-command-name";
            name.textContent = command.name;
            const description = document.createElement("span");
            description.textContent = command.description;
            option.append(name, description);
            option.addEventListener("pointerdown", event => event.preventDefault());
            option.addEventListener("click", () => fill(index));
            popup.append(option);
        }
        if (!popup.isConnected) document.body.append(popup);
        input.setAttribute("aria-autocomplete", "list");
        input.setAttribute("aria-controls", popup.id);
        input.setAttribute("aria-expanded", "true");
        position();
        if (input) highlight(0);
    }

    document.addEventListener("input", event => {
        if (isChatInput(event.target) && !event.isComposing) show(event.target);
    }, { signal });
    document.addEventListener("focusin", event => {
        if (isChatInput(event.target)) show(event.target);
    }, { signal });
    document.addEventListener("focusout", event => {
        if (event.target === input && !popup.contains(event.relatedTarget)) close();
    }, { signal });
    document.addEventListener("compositionstart", event => {
        if (event.target === input) close();
    }, { signal });
    document.addEventListener("compositionend", event => {
        if (isChatInput(event.target)) show(event.target);
    }, { signal });
    document.addEventListener("pointerdown", event => {
        if (input && event.target !== input && !popup.contains(event.target)) close();
    }, { capture: true, signal });
    document.addEventListener("keydown", event => {
        if (!input || event.target !== input || event.isComposing || event.keyCode === 229) return;
        if (event.ctrlKey || event.metaKey || event.altKey || event.shiftKey) return;
        if (!["ArrowDown", "ArrowUp", "Tab", "Enter", "Escape"].includes(event.key)) return;
        // Capture before Streamlit handles Enter; choosing a candidate must never submit it.
        event.preventDefault();
        event.stopPropagation();
        if (event.key === "Escape") close();
        else if (event.key === "ArrowDown") highlight(selectedIndex + 1);
        else if (event.key === "ArrowUp") highlight(selectedIndex - 1);
        else fill(selectedIndex);
    }, { capture: true, signal });
    window.addEventListener("resize", position, { signal });
    document.addEventListener("scroll", position, { capture: true, signal });
    const observer = new MutationObserver(position);
    observer.observe(document.body, { childList: true, subtree: true });
    window.manasukeCommandAutocomplete = {
        dispose() {
            controller.abort();
            observer.disconnect();
            close();
        },
    };
}
