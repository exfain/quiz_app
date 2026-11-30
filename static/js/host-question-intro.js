(() => {
    if (window.HostQuestionIntro) return;
    const monitorButtons = [
        '.send-question-btn', '.start-set-btn', '[data-host-list-action]',
        '#sendPreparedQuestionBtn', '#sendQuestionBtn', '#startQuestionBtn',
        '#startRoundBtn', '#target-game #prepare', '#target-game #start',
    ].join(', ');
    const buttons = new Map();
    let unlockAt = 0;
    let latestServerNow = 0;
    let timer;
    let observer;

    function selector() {
        if (document.getElementById('duel-match')) return '#host-controls #start';
        if (document.getElementById('tournament')) return '#tournament #draw';
        return monitorButtons;
    }

    function disableButtons() {
        for (const button of document.querySelectorAll(selector())) {
            if (buttons.has(button)) continue;
            buttons.set(button, button.getAttribute('aria-disabled'));
            button.setAttribute('aria-disabled', 'true');
            button.classList.add('host-question-intro-locked');
        }
    }

    function unlockButtons() {
        observer?.disconnect();
        observer = null;
        for (const [button, previous] of buttons) {
            button.classList.remove('host-question-intro-locked');
            if (button.getAttribute('aria-disabled') !== 'true') continue;
            if (previous === null) button.removeAttribute('aria-disabled');
            else button.setAttribute('aria-disabled', previous);
        }
        buttons.clear();
    }

    function update(intro) {
        if (!intro?.question_start_allowed_at) return;
        const serverNow = Date.parse(intro.server_now);
        const deadline = Date.parse(intro.question_start_allowed_at);
        if (!Number.isFinite(serverNow) || !Number.isFinite(deadline) || serverNow < latestServerNow) return;
        latestServerNow = serverNow;
        const remaining = deadline - serverNow;
        unlockAt = performance.now() + remaining;
        clearTimeout(timer);
        if (remaining <= 0) {
            unlockButtons();
            return;
        }
        disableButtons();
        if (!observer) {
            observer = new MutationObserver(disableButtons);
            observer.observe(document.body, {childList: true, subtree: true});
        }
        timer = setTimeout(unlockButtons, remaining);
    }

    document.addEventListener('click', event => {
        if (performance.now() >= unlockAt || !event.target.closest(selector())) return;
        event.preventDefault();
        event.stopImmediatePropagation();
    }, true);
    window.HostQuestionIntro = {update};
})();
