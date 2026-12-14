(() => {
    const prompts = new WeakMap();
    const optionFrames = new WeakMap();

    function syncPrompt(element, state, text = element?.textContent ?? '') {
        if (!element) return;
        const animate = state.question_phase === 'prompt_visible' && !!state.question_presented_at;
        const key = animate ? state.question_presented_at : null;
        const previous = prompts.get(element);
        if (previous?.key === key && previous.text === text) return;
        if (previous) cancelAnimationFrame(previous.frame);
        if (!animate) {
            if (element.textContent !== text || previous?.key) element.textContent = text;
            prompts.set(element, {key, text});
            return;
        }

        const timeline = {
            text,
            presentedAt: state.question_presented_at,
            serverNow: state.server_now,
            receivedAt: state.receivedAt ?? performance.now(),
            millisecondsPerCharacter: state.question_reveal_ms_per_character,
        };
        const characters = QuestionTypewriter.unicodeCharacters(text);
        const visible = document.createTextNode('');
        const pending = document.createElement('span');
        const hiddenText = document.createTextNode('');
        pending.className = 'host-reveal-pending';
        pending.append(hiddenText);
        element.replaceChildren(visible, pending);

        const animation = {key, text, frame: null};
        prompts.set(element, animation);
        let lastCount = -1;
        function paint() {
            if (!element.isConnected) return;
            const count = QuestionTypewriter.visibleCharacterCount(timeline);
            if (count !== lastCount) {
                visible.data = characters.slice(0, count).join('');
                hiddenText.data = characters.slice(count).join('');
                lastCount = count;
            }
            if (count < characters.length) animation.frame = requestAnimationFrame(paint);
        }
        paint();
    }

    function syncOptions(container, state) {
        const options = [...container.querySelectorAll('[data-host-reveal-option]')];
        if (!options.length) return;
        cancelAnimationFrame(optionFrames.get(options[0]));
        const contentAt = Date.parse(state.content_revealed_at || '');
        const serverNow = Date.parse(state.server_now || '');
        const answeringAt = Date.parse(state.answering_started_at || '');
        const receivedAt = state.receivedAt ?? performance.now();
        const stagger = Math.max(0, Number(state.answer_reveal_stagger_ms) || 300);
        const waiting = state.question_phase === 'prompt_visible';
        function paint() {
            if (!container.isConnected || !options[0].isConnected) return;
            const now = serverNow + Math.max(0, performance.now() - receivedAt);
            const animating = !waiting && Number.isFinite(contentAt) && Number.isFinite(now)
                && (state.question_phase === 'content_visible' || now < answeringAt);
            let remaining = false;
            options.forEach((option, index) => {
                const pending = waiting || (animating && now < contentAt + index * stagger);
                option.classList.toggle('host-reveal-pending', pending);
                remaining ||= pending;
            });
            if (remaining && animating) optionFrames.set(options[0], requestAnimationFrame(paint));
        }
        paint();
    }

    function sync(container, state) {
        if (!container) return;
        syncPrompt(container.querySelector('[data-host-reveal-prompt]'), state);
        syncOptions(container, state);
    }

    window.HostQuestionReveal = {sync, syncPrompt};
    const initial = document.getElementById('hostRevealTimeline');
    if (initial) sync(document, initial.dataset);
})();
