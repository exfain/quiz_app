/* Regular multiplayer host lists only. Keep the original controls and handlers. */
(() => {
    const label = 'Bereits gespielt';
    const history = document.getElementById('hostPlayedQuestionIds');
    let played = new Set((history ? JSON.parse(history.textContent) : []).map(String));

    function markRow(row, isPlayed) {
        row.toggleAttribute('data-host-played', isPlayed);
        let hint = row.querySelector('.host-list-played-label');
        if (!isPlayed) {
            hint?.remove();
            return;
        }
        if (!hint) {
            hint = document.createElement('span');
            hint.className = 'host-list-played-label';
            hint.textContent = label;
        }
        const question = row.querySelector('.host-list-question') || row;
        if (hint.parentElement !== question) {
            hint.classList.remove('host-list-extras');
            question.append(hint);
        }
    }

    function updatePlayedRows() {
        for (const row of document.querySelectorAll(
            '[data-host-question-item], .host-native-question-list .host-list-entry, .set-question-row[data-question-id]'
        )) {
            markRow(row, played.has(row.dataset.questionId));
        }
        const picker = document.querySelector('.host-list-task-picker');
        if (picker) {
            const select = picker.querySelector('#task');
            for (const option of select.options) {
                const title = option.dataset.taskTitle;
                if (!title) continue;
                const text = played.has(option.value) ? `${title} · ${label}` : title;
                if (option.textContent !== text) option.textContent = text;
            }
            markRow(picker, played.has(select.value));
        }
    }

    window.HostQuestionList = {
        isPlayed: id => played.has(String(id)),
        markPlayed(id) {
            if (id == null) return;
            played.add(String(id));
            updatePlayedRows();
        },
        setPlayed(ids) {
            played = new Set(ids.filter(id => id != null).map(String));
            updatePlayedRows();
        },
    };

    const field = (label, className, content) => {
        const box = document.createElement('div');
        box.className = 'host-list-field ' + className;
        const caption = document.createElement('span');
        caption.className = 'host-list-label';
        caption.textContent = label;
        box.append(caption, content);
        return box;
    };

    function enhance(item, kind, index) {
        if (item.dataset.hostListStyled) return;
        const text = item.querySelector('[data-host-question-text-target]');
        const button = item.querySelector('.send-question-btn, .start-set-btn');
        if (!text || !button) return;
        const controls = button.parentElement;
        const answer = item.querySelector({
            assign: '.question-preview', who: '.question-preview', who_that: '.question-answer',
            blackjack: '.question-preview', wer_weiss_mehr: '.small.text-muted',
        }[kind] || '.question-answers');
        if (!answer) return;
        for (const label of answer.querySelectorAll('strong')) {
            if (/^(Correct Answer|Answer|Antwort|People):$/i.test(label.textContent.trim())) label.hidden = true;
        }
        if (kind === 'assign') {
            const left = answer.querySelector('.left-preview > strong');
            const right = answer.querySelector('.right-preview > strong');
            if (left) left.textContent = 'Links:';
            if (right) right.textContent = 'Rechts:';
        }
        item.dataset.hostListStyled = 'true';
        item.classList.add('host-list-entry');
        const question = field(kind === 'assign' ? 'Aufgabe' : 'Frage', 'host-list-question', text);
        const image = item.querySelector('.question-image');
        if (image) question.append(image);
        if (kind === 'wer_weiss_mehr') {
            for (const badge of item.querySelectorAll('.fw-bold .badge')) question.append(badge);
        }
        const result = field({assign: 'Paare', who: 'Personen', sorting_ladder: 'Lösung',
            wer_weiss_mehr: 'Umfang'}[kind] || 'Antwort', 'host-list-answer', answer);
        for (const child of [...item.children]) {
            if (child !== controls) child.classList.add('host-list-extras');
        }
        controls.classList.add('host-list-controls');
        controls.prepend(result);
        const input = controls.querySelector('input[type="number"]');
        if (input) {
            let timer = input.parentElement;
            if (timer === controls) {
                timer = document.createElement('div');
                controls.insertBefore(timer, input);
                timer.append(input);
            }
            timer.classList.add('host-list-time');
            const oldLabel = timer.querySelector('small, label');
            const label = document.createElement('label');
            label.textContent = kind === 'clue_rush' ? 'Hinweis (Sek.)' : 'Zeit in Sek.';
            // The Clue Rush value is the interval between clues, not a round deadline.
            if (kind === 'clue_rush') label.title = 'Zeit bis zum nächsten Hinweis';
            if (!input.id) input.id = 'hostListTime-' + kind + '-' + index;
            label.htmlFor = input.id;
            if (oldLabel) oldLabel.replaceWith(label);
            else timer.prepend(label);
        }
        item.prepend(question);
    }

    document.addEventListener('DOMContentLoaded', () => {
        for (const root of document.querySelectorAll('[data-host-layout], .quiz-monitor-pilot')) {
            const kind = root.dataset.hostLayout || 'quiz';
            // Estimation already supplies the reference markup and sizing.
            if (['buzzer', 'host_points'].includes(kind)) continue;
            if (kind === 'target') {
                const select = root.querySelector('#task');
                const prepare = root.querySelector('#prepare');
                if (select && prepare) {
                    const label = select.closest('label');
                    const entry = document.createElement('div');
                    entry.className = 'host-list-entry host-list-task-picker';
                    label.before(entry);
                    entry.append(field('Aufgabe', 'host-list-question', select), prepare);
                    select.setAttribute('aria-label', 'Aufgabe wählen');
                    select.addEventListener('change', updatePlayedRows);
                    label.remove();
                }
            }
            function refresh() {
                if (kind === 'target') {
                    const picker = root.querySelector('.host-list-task-picker');
                    const hidden = !!root.querySelector('#task')?.hidden && !!root.querySelector('#prepare')?.hidden;
                    if (picker && picker.hidden !== hidden) picker.hidden = hidden;
                }
                const lists = kind === 'estimation' ? [] : root.querySelectorAll('#availableQuestions, #questionList');
                for (const list of lists) {
                    if (!list.classList.contains('host-question-list')) list.classList.add('host-question-list');
                    list.querySelectorAll('[data-host-question-item]').forEach((item, index) => enhance(item, kind, index));
                }
                for (const proxy of root.querySelectorAll('[data-host-list-action]')) {
                    const original = document.getElementById(proxy.dataset.hostListAction);
                    const disabled = !original || original.disabled || original.hidden || original.classList.contains('d-none');
                    if (proxy.disabled !== disabled) proxy.disabled = disabled;
                }
                updatePlayedRows();
            }
            root.addEventListener('click', event => {
                const button = event.target.closest('[data-host-list-action]');
                if (!button || button.disabled) return;
                const original = document.getElementById(button.dataset.hostListAction);
                const select = document.getElementById(button.dataset.hostListSelect);
                if (!original || original.disabled || !select || select.disabled) return;
                select.value = button.dataset.questionId;
                select.dispatchEvent(new Event('change', {bubbles: true}));
                original.click();
            });
            let queued = false;
            new MutationObserver(() => {
                if (queued) return;
                queued = true;
                queueMicrotask(() => {queued = false; refresh();});
            }).observe(root, {childList: true, subtree: true, attributes: true, attributeFilter: ['disabled', 'class', 'hidden']});
            refresh();
        }
    }, {once: true});
})();
