/* Host-only presentation of existing response projections. No grading or writes. */
(() => {
    const labels = {correct: ['✓', 'Richtig'], incorrect: ['X', 'Falsch'], waiting: ['W', 'Noch keine Antwort'],
        submitted: ['A', 'Abgegeben, ohne Richtig/Falsch-Bewertung'], eliminated: ['–', 'Ausgeschieden'],
        partial: ['~', 'Teilweise richtig'], selected: ['A', 'Auswahl vorhanden, noch nicht eingeloggt']};
    function text(parent, tag, value, className = '') {
        const node = document.createElement(tag);
        node.className = className;
        node.textContent = String(value ?? '');
        parent.append(node);
        return node;
    }
    function status(parent, state) {
        const [symbol, label] = labels[state] || labels.submitted;
        const node = text(parent, 'span', symbol, 'host-response-status');
        node.dataset.status = state;
        node.title = label;
        node.setAttribute('aria-label', label);
    }
    function render(container, rows, names = []) {
        if (!container) return;
        const groups = new Map(names.map(name => [name, []]));
        for (const row of rows) {
            if (!groups.has(row.name)) groups.set(row.name, []);
            groups.get(row.name).push(row);
        }
        const open = new Set([...container.querySelectorAll('details[open]')].map(node => node.dataset.participant));
        container.classList.add('host-response-list');
        container.replaceChildren();
        for (const [name, answers] of groups) {
            const first = answers[0] || {state: 'waiting'};
            const expanded = answers.length > 1 || first.details;
            const item = document.createElement(expanded ? 'details' : 'div');
            item.className = (answers.length ? 'response-item ' : '') + 'host-response-item';
            item.dataset.participant = name;
            if (expanded) item.open = open.has(name);
            const line = document.createElement(expanded ? 'summary' : 'div');
            line.className = 'host-response-line';
            item.append(line);
            text(line, 'span', name, 'response-name').title = name;
            const graded = answers.every(a => ['correct', 'incorrect'].includes(a.state));
            status(line, answers.every(a => a.state === first.state) ? first.state : graded ? 'partial' : 'submitted');
            const value = answers.length > 1 ? `${answers.length} Antworten` : first.answer;
            const hasValue = value != null && value !== '';
            text(line, 'span', hasValue ? value : '', hasValue ? 'response-answer' : 'host-response-empty');
            text(line, 'span', answers.length > 1 ? '' : first.context || '', 'host-response-context');
            text(line, 'span', answers.length > 1 ? '' : first.points ?? '', 'host-response-points');
            if (expanded) {
                text(line, 'span', 'Details', 'host-response-disclosure');
                const body = document.createElement('div');
                body.className = 'host-response-expanded';
                for (const answer of answers) {
                    if (answer.details) body.append(answer.details());
                    else {
                        const detail = text(body, 'div', '', 'host-response-detail');
                        status(detail, answer.state);
                        text(detail, 'span', answer.answer ?? '');
                        text(detail, 'span', answer.context || '');
                        if (answer.controls) detail.append(answer.controls());
                    }
                }
                item.append(body);
            } else if (first.controls) line.append(first.controls());
            container.append(item);
        }
        if (!groups.size) text(container, 'p', 'Noch keine Teilnehmerantworten.', 'no-responses');
    }
    const names = () => [...document.querySelectorAll('.participant-item .participant-name')].map(n => n.textContent.trim());
    function matchesRound(response, questionId, roundNumber) {
        return !!questionId && Number(response?.question_id) === Number(questionId)
            && response?.round_number != null && Number(response.round_number) === Number(roundNumber);
    }
    const number = value => Number(value).toLocaleString('de-DE', {maximumFractionDigits: 2});
    function button(className, answerId, fieldKey) {
        const node = document.createElement('button');
        node.type = 'button';
        node.className = 'btn btn-sm btn-outline-success ' + className;
        node.textContent = 'Als richtig werten';
        node.dataset.answerId = answerId;
        if (fieldKey != null) node.dataset.fieldKey = fieldKey;
        return node;
    }
    function answers(kind, container, responses) {
        const numeric = ['estimation', 'blackjack', 'who'].includes(kind);
        const rows = responses.map(response => {
            const fields = response.field_results || [];
            const context = kind === 'clue_rush' && response.submitted_clue_number ? `Hinweis ${response.submitted_clue_number}`
                : kind === 'estimation' && response.percentage_difference != null ? `Abweichung ${number(response.percentage_difference)} %`
                : kind === 'who' && response.correct_identifications != null ? `${response.correct_identifications}/${response.total_people} Zuordnungen`
                : kind === 'blackjack' && response.total_points != null ? `Gesamt ${response.total_points} Sterne` : '';
            const row = {name: response.participant_name, state: typeof response.is_correct === 'boolean' && !numeric
                ? response.is_correct ? 'correct' : 'incorrect' : 'submitted',
                answer: response.formatted_answer ?? response.formatted_user_answer ?? response.answer_text ?? response.user_answer
                    ?? (response.selected_liars_names || []).join(', '),
                context: [context, response.is_manual_override ? 'manuell korrigiert' : ''].filter(Boolean).join(' · '),
                points: response.points_earned != null ? `${response.points_earned} ${kind === 'blackjack' ? 'Sterne' : 'P.'}` : ''};
            if (response.can_mark_correct) row.controls = () => button('promote-correct-btn', response.answer_id);
            if (fields.length > 1) {
                const correct = fields.filter(f => f.is_correct === true).length;
                if (correct && correct < fields.length) row.state = 'partial';
                row.answer = `${correct}/${fields.length} Teilantworten richtig`;
                row.details = () => {
                    const body = document.createElement('div');
                    for (const field of fields) {
                        const line = text(body, 'div', '', 'host-response-detail');
                        status(line, typeof field.is_correct === 'boolean' ? field.is_correct ? 'correct' : 'incorrect' : 'submitted');
                        text(line, 'span', `${field.label || field.key}: ${field.answer ?? ''}`);
                        if (field.is_correct === false) line.append(button('promote-field-correct-btn', response.answer_id, field.key));
                    }
                    if (row.controls) body.append(row.controls());
                    return body;
                };
            }
            return row;
        });
        render(container, rows, names());
    }
    window.HostResponseList = {render, answers, names, matchesRound, status, text, number};
})();
