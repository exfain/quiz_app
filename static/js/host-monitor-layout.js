/* Presentation only: retain the monitors' original nodes, listeners and state. */
(() => {
    const visible = node => !!node && !node.closest('[hidden], .d-none')
        && getComputedStyle(node).display !== 'none';
    const card = node => node?.closest('.card');
    const add = (node, name) => node?.classList.add(name);
    const caption = (button, value) => {
        const text = [...button.childNodes].find(node => node.nodeType === Node.TEXT_NODE && node.textContent.trim());
        if (text) text.textContent = ' ' + value;
        else if (!button.childElementCount) button.textContent = value;
    };

    function mountQuestionClock(phase, source, clueClock = false) {
        if (!source) return;
        const clock = document.createElement('div');
        clock.className = 'host-question-clock';
        const face = document.createElement('span');
        face.className = 'host-question-clock-face';
        face.setAttribute('role', 'timer');
        const clockCaption = clueClock ? document.createElement('span') : null;
        if (clockCaption) {
            clockCaption.className = 'host-question-clock-caption';
            clockCaption.setAttribute('aria-hidden', 'true');
            clock.append(clockCaption);
        }
        // Leave the native text and visibility controls intact for each monitor.
        source.classList.remove('ms-auto', 'host-question-clock');
        source.classList.add('host-question-clock-source');
        source.setAttribute('aria-hidden', 'true');
        clock.append(source, face);
        phase.append(clock);

        const refresh = () => {
            const value = source.textContent.trim();
            const seconds = value.match(/^(\d+)(?:\s*(?:s|Sekunden))?$/);
            const minutesAndSeconds = value.match(/^(\d+):([0-5]\d)$/);
            const total = seconds ? Number(seconds[1])
                : minutesAndSeconds ? Number(minutesAndSeconds[1]) * 60 + Number(minutesAndSeconds[2]) : null;
            clock.hidden = source.hidden || getComputedStyle(source).display === 'none'
                || total === null || (clueClock && total === 0);
            if (clock.hidden) return;
            const nextClue = source.dataset.hostClockCaption === 'next-clue';
            if (clockCaption) {
                const text = nextClue ? 'Nächster Hinweis' : 'Rundenende';
                if (clockCaption.textContent !== text) clockCaption.textContent = text;
            }
            const label = nextClue ? 'Zeit bis zum nächsten Hinweis'
                : clueClock ? 'Zeit bis zum Rundenende' : 'Verbleibende Zeit';
            const formatted = `${String(Math.floor(total / 60)).padStart(2, '0')}:${String(total % 60).padStart(2, '0')}`;
            if (face.textContent !== formatted) face.textContent = formatted;
            face.setAttribute('aria-label', `${label}, ${total} Sekunden`);
        };
        new MutationObserver(refresh).observe(source, {subtree: true, childList: true, characterData: true,
            attributes: true, attributeFilter: ['class', 'style', 'hidden', 'data-host-clock-caption']});
        refresh();
        return face;
    }

    function mountQuestionPhase(root, kind, header) {
        if (!header || kind === 'host_points') return;
        const phase = document.createElement('div');
        phase.className = 'host-question-phase';
        const label = document.createElement('strong');
        label.className = 'host-question-phase-label';
        label.setAttribute('role', 'status');
        phase.append(label);
        header.after(phase);

        const reviewBadge = root.querySelector('#questionEndedStatus');
        if (reviewBadge) phase.append(reviewBadge);

        const timers = {
            clue_rush: '#quizTimer', where: '#timeLeft', wann_war_das: '#hostQuestionTime',
            wer_weiss_mehr: '#timerBox', target: '#timer',
        };
        const clockFace = mountQuestionClock(
            phase, root.querySelector(timers[kind] || '#activeQuestion .question-timer'), kind === 'clue_rush',
        );

        const progress = document.createElement('div');
        progress.className = 'host-question-progress';
        header.append(progress);
        const nativeProgress = root.querySelector('#activeQuestion [data-host-round-progress]');
        if (nativeProgress) progress.append(nativeProgress);
        const labels = {
            overview: '', prepared: 'Frage vorbereitet', review: 'Antwortphase beendet',
            prompt_visible: 'Frage vorgestellt', content_visible: 'Inhalt aufgedeckt',
            answering_open: 'Antwortphase läuft', question: 'Antwortphase läuft',
        };
        return (screen, gameStatus) => {
            const monitor = window.adminGameMonitor;
            const questionPhase = monitor?.questionPhase;
            const nativePhase = root.querySelector('#monitorPhaseLabel, #roundStateBadge')?.textContent.trim();
            const targetAnswering = kind === 'target' && root.querySelector('#target-game')?.dataset.phase === 'answering';
            const runningClock = visible(clockFace) && clockFace.textContent !== '00:00';
            const timedRound = ['assign', 'sorting_ladder'].includes(kind) && questionPhase === 'answering_open'
                && screen === 'question' && runningClock;
            const estimationWithoutCountdown = kind === 'estimation' && screen === 'question'
                && (!questionPhase || (questionPhase === 'answering_open' && !runningClock));
            const gamePhase = targetAnswering || timedRound ? labels.answering_open : root.dataset.hostPhaseText
                || (kind === 'target' && root.querySelector('#phase')?.textContent.trim());
            const value = gameStatus === 'inactive' ? 'Spiel pausiert'
                : gameStatus === 'completed' ? 'Spiel beendet'
                : estimationWithoutCountdown ? 'Frage angezeigt'
                : gamePhase || (['overview', 'prepared', 'review'].includes(screen) ? labels[screen]
                    : nativePhase || labels[questionPhase] || labels[screen] || '');
            const showReviewBadge = value === labels.review && visible(reviewBadge) && phase.contains(reviewBadge);
            if (label.hidden !== showReviewBadge) label.hidden = showReviewBadge;
            if (label.textContent !== value) label.textContent = value;

            if (nativeProgress) return;
            let count = root.dataset.hostRoundText || '';
            if (kind === 'sorting_ladder' && monitor?.currentRoundNumber > 0) {
                count = `Runde ${monitor.currentRoundNumber}`;
                if (monitor.totalRoundsForQuestion > 0) count += ` von ${monitor.totalRoundsForQuestion}`;
            } else if (kind === 'buzzer') {
                const round = root.querySelector('#hostRoundNumber')?.textContent.trim();
                if (Number(round) > 0) count = `Runde ${round}`;
            } else if (kind === 'where') {
                const question = root.querySelector('#questionProgress')?.textContent.trim();
                if (parseInt(question, 10) > 0) count = `Frage ${question}`;
            } else if (['estimation', 'who_that', 'clue_rush'].includes(kind) && screen === 'question') {
                const question = root.dataset.hostProgress;
                if (parseInt(question, 10) > 0) count = `Frage ${question}`;
            }
            if (progress.textContent !== count) progress.textContent = count;
        };
    }

    function mount(root) {
        const kind = root.dataset.hostLayout;
        const legacy = root.querySelector('.quiz-status-header');
        const statusBar = root.querySelector('.host-status-bar');
        const originalHeader = legacy || statusBar || (kind === 'wer_weiss_mehr'
            ? root.querySelector(':scope > .d-flex') : null);
        const title = originalHeader?.querySelector('.quiz-title, .qa-game-title-font')
            || root.querySelector(':scope > h2, .vhs-theme-header h1');
        const navbar = document.querySelector('.navbar-content');
        if (!navbar || !title) return;
        document.body.classList.add('host-layout-page');
        document.querySelector('.navbar-left .page-title')?.setAttribute('hidden', '');
        const identity = document.createElement('div');
        identity.className = 'host-monitor-content quiz-navbar-identity host-layout-identity';
        if (root.dataset.hostGameTitle) title.textContent = root.dataset.hostGameTitle;
        identity.append(title);
        const type = document.createElement('span');
        type.className = 'host-layout-type quiz-type-label';
        type.textContent = 'Spieltyp: ' + root.dataset.hostGameLabel;
        identity.append(type);
        document.querySelector('.navbar-left').append(identity);
        const controls = document.createElement('div');
        controls.className = 'host-monitor-content quiz-header-actions quiz-navbar-controls host-layout-global-controls';
        navbar.append(controls);
        const options = document.createElement('div');
        options.className = 'quiz-start-controls';
        const actions = document.createElement('div');
        actions.className = 'quiz-running-controls';
        actions.setAttribute('aria-label', 'Spielsteuerung');
        controls.append(options);
        const status = root.querySelector('.status-badge, #statusBadge, #hostGameStatus, #gameStatus')
            || document.createElement('span');
        status.classList.add('host-layout-status');
        status.setAttribute('aria-label', 'Spielstatus');
        actions.append(status);
        for (const id of ['startQuizBtn', 'startGameBtn', 'setInactiveBtn', 'endQuizBtn', 'endGameBtn', ...(kind === 'target' ? ['finish'] : []), 'backToHubBtn']) {
            const button = root.querySelector('#' + id);
            if (button) (button.hasAttribute('data-host-game-leave') ? controls : actions).append(button);
        }
        for (const link of root.querySelectorAll('[data-host-game-leave]')) controls.append(link);
        controls.append(actions);
        for (const button of controls.querySelectorAll('[data-host-game-leave]')) caption(button, 'Zur Hubübersicht');
        for (const button of actions.querySelectorAll('#endQuizBtn, #endGameBtn, #finish')) {
            caption(button, 'Spiel beenden');
            button.classList.remove('btn-warning', 'btn-outline-secondary');
            button.classList.add('btn', 'btn-outline-danger');
        }
        for (const button of actions.querySelectorAll('#startQuizBtn, #startGameBtn')) {
            button.classList.remove('btn-primary', 'btn-outline-secondary');
            button.classList.add('btn', 'btn-success');
        }
        for (const button of actions.querySelectorAll('#setInactiveBtn')) {
            caption(button, 'Spiel deaktivieren');
            button.classList.remove('btn-outline-secondary');
            button.classList.add('btn', 'btn-outline-warning');
        }
        for (const button of controls.querySelectorAll('button:not(.btn), a:not(.btn)')) {
            button.classList.add('btn', 'btn-outline-secondary');
        }
        // The compact navbar makes Start reachable before the initial socket
        // opens. Legacy handlers cannot send then; retain the same handler and
        // temporarily gate only otherwise enabled buttons on that connection.
        const socket = window.adminGameMonitor?.websocket;
        const start = controls.querySelector('[data-host-game-start]');
        if (start && !start.disabled && socket?.readyState === WebSocket.CONNECTING) {
            start.disabled = true;
            start.dataset.hostLayoutConnecting = '1';
            const release = () => {
                if (start.dataset.hostLayoutConnecting !== '1') return;
                delete start.dataset.hostLayoutConnecting;
                if (start.dataset.hostStartChecking !== '1'
                    && !['completed', 'cancelled'].includes(document.body.dataset.hostGameStatus)) start.disabled = false;
            };
            for (const event of ['open', 'close', 'error']) socket.addEventListener(event, release, {once: true});
        }
        for (const id of ['playTutorialToggle', 'showTutorialToggle', 'scoringModeSelect']) {
            const input = root.querySelector('#' + id);
            const group = input?.closest('.form-check, .scoring-mode-panel, label');
            if (group) {
                if (id !== 'scoringModeSelect') group.classList.add('host-layout-tutorial-option');
                options.append(group);
            }
        }
        // Keep count/timer hooks mounted, even when they no longer occupy a header.
        if (originalHeader) originalHeader.hidden = true;
        root.querySelector('.vhs-theme-header')?.setAttribute('hidden', '');
        const tools = document.createElement('div');
        tools.className = 'host-layout-overview-tools';
        if (kind === 'where') {
            const navigation = root.querySelector(':scope > .where-controls');
            if (navigation) tools.append(navigation);
        }
        root.prepend(tools);

        if (kind === 'target') {
            const game = root.querySelector('#target-game');
            const grid = document.createElement('div');
            grid.className = 'row';
            const left = document.createElement('div');
            const right = document.createElement('div');
            const main = document.createElement('section');
            main.className = 'card';
            const live = document.createElement('section');
            live.className = 'card';
            const heading = document.createElement('h2');
            heading.className = 'card-header';
            heading.textContent = 'Teamstatus und Antworten';
            live.append(heading);
            for (const id of ['progress', 'corrections']) live.append(root.querySelector('#' + id));
            for (const id of ['waiting', 'question-card', 'host-controls']) main.append(root.querySelector('#' + id));
            left.append(main); right.append(live); grid.append(left, right); game.append(grid);
        }

        const primarySelectors = {
            where: '#questionText', wann_war_das: '#questionPreview',
            wer_weiss_mehr: '#currentSet', buzzer: '#currentBuzzName',
            host_points: '#participantRows', target: '#question-card',
        };
        const responseSelectors = {
            where: '#whereHostResponses', wann_war_das: '#answerRows',
            wer_weiss_mehr: '#responsesBox', buzzer: '#buzzRows',
            host_points: '#scoreRows', target: '#corrections',
        };
        const primary = card(root.querySelector(primarySelectors[kind] || '.question-panel'))
            || root.querySelector(primarySelectors[kind]);
        const responses = card(root.querySelector(responseSelectors[kind] || '#liveResponses, #roundAnswerStatusList'))
            || root.querySelector(responseSelectors[kind]);
        const roster = card(root.querySelector('#participantsList, #participantsBox, #whereLeaderboard'))
            || (kind === 'wann_war_das' ? card(root.querySelector('#scoreRows')) : null);
        const participants = roster || card(root.querySelector('#participantRows'));
        const participantHeading = participants?.querySelector('.card-header h2, .card-header h5, .card-header h6');
        let participantCount;
        if (participantHeading) {
            participantCount = participants.querySelector('.card-header #participantBadge, .card-header #participantCount')
                || document.createElement('span');
            participantCount.classList.add('host-layout-roster-count');
            participantHeading.replaceChildren('Teilnehmer (', participantCount, ')');
            participants.classList.add('host-layout-participants');
            participants.querySelector('.card-header').classList.add('host-layout-roster-header');
        }
        const listLabels = {assign: 'Aufgabenliste', sorting_ladder: 'Setliste', wer_weiss_mehr: 'Setliste', target: 'Aufgabenliste'};
        let primaryHeader = primary?.querySelector(':scope > .card-header');
        if (!primaryHeader && kind === 'target') {
            primaryHeader = document.createElement('div');
            primaryHeader.className = 'card-header';
            primaryHeader.append(document.createElement('h2'));
            primary.prepend(primaryHeader);
        }
        const primaryHeading = primaryHeader?.querySelector('h2, h5, h6');
        const questionBank = root.querySelector('[data-bs-target="#questionBankModal"]');
        if (questionBank) caption(questionBank, 'Fragensammlung');
        const sets = root.querySelector('.set-overview-card');
        if (sets) {
            sets.classList.add('host-layout-list-panel');
            const heading = sets.querySelector('.card-header h5');
            if (heading) caption(heading, 'Setliste');
        }
        const leaderboard = root.querySelector('#showLeaderboardBtn');
        if (leaderboard && roster?.querySelector('.card-header')) {
            const heading = roster.querySelector('.card-header');
            heading.classList.add('host-layout-roster-header');
            leaderboard.classList.add('host-layout-leaderboard-toggle');
            heading.append(leaderboard);
        }
        const grid = primary?.closest('.row');
        if (grid && root.contains(grid)) {
            add(grid, 'host-layout-grid');
            for (const column of grid.children) add(column, 'host-layout-column');
            for (const panel of grid.querySelectorAll('.host-layout-column > .card')) add(panel, 'host-layout-secondary');
            if (kind === 'blackjack') {
                const sets = root.querySelector('.set-overview-card');
                if (sets) grid.prepend(sets);
                const scoring = card(root.querySelector('#blackjackScoringModeSelect'));
                if (scoring) tools.append(scoring);
            }
        }
        add(primary, 'host-layout-primary');
        add(responses, 'host-layout-responses');
        add(roster, 'host-layout-roster');
        if (kind === 'host_points') {
            const nextRound = root.querySelector('#nextRoundBtn');
            if (nextRound && primary) primary.querySelector('.card-body').prepend(nextRound);
        }
        const context = document.createElement('div');
        context.className = 'host-layout-context';
        const stage = document.createElement('strong');
        stage.setAttribute('role', 'status');
        const progress = document.createElement('span');
        context.append(stage, progress);
        (grid || root).prepend(context);
        if (kind === 'where' || kind === 'blackjack') {
            const original = root.querySelector(kind === 'where' ? '#questionProgress' : '#questionNumber')
                ?.closest(kind === 'where' ? 'p' : '.meta-item');
            if (original) { context.append(original); progress.hidden = true; }
        }
        const updateQuestionPhase = mountQuestionPhase(root, kind, primaryHeader);
        if (kind === 'wann_war_das') {
            const metrics = document.createElement('div');
            metrics.className = 'host-layout-question-metrics';
            for (const id of ['currentTolerance', 'currentPoints']) {
                const value = root.querySelector('#' + id);
                if (value) metrics.append(value.parentElement);
            }
            primary?.querySelector('.host-question-clock')?.before(metrics);
        }

        function refresh() {
            // These are existing server-confirmed status projections, not a new
            // game state. Where/Target previously had no separate status badge.
            const statusText = status.textContent.trim().toLowerCase();
            const statusSource = document.body.dataset.hostGameStatus === 'completed' ? 'completed'
                : kind === 'where' ? document.body.dataset.hostGameStatus
                : kind === 'target' ? root.querySelector('#target-game')?.dataset.hostGameStatus
                : ['waiting', 'active', 'inactive', 'completed', 'cancelled'].includes(statusText) ? statusText
                : [...status.classList].find(name => name.startsWith('status-') && name !== 'status-badge')?.slice(7);
            if (status.dataset.hostStatus !== (statusSource || '')) status.dataset.hostStatus = statusSource || '';
            if (['where', 'target'].includes(kind)) {
                const label = {active: 'Active', waiting: 'Wartet', inactive: 'Inaktiv', completed: 'Spiel beendet', cancelled: 'Abgebrochen'}[statusSource] || 'Verbinde …';
                if (status.textContent !== label) status.textContent = label;
            }
            if (['waiting', 'active', 'inactive', 'completed', 'cancelled'].includes(statusSource)) {
                for (const option of options.querySelectorAll('.host-layout-tutorial-option')) {
                    const hide = statusSource !== 'waiting';
                    if (option.hidden !== hide) option.hidden = hide;
                }
                for (const id of ['startQuizBtn', 'startGameBtn', 'setInactiveBtn', 'endQuizBtn', 'endGameBtn', ...(kind === 'target' ? ['finish'] : [])]) {
                    const button = actions.querySelector('#' + id);
                    if (!button) continue;
                    const starting = id === 'startQuizBtn' || id === 'startGameBtn';
                    const show = starting ? ['waiting', 'inactive'].includes(statusSource) : statusSource === 'active';
                    if (button.classList.contains('d-none') === show) button.classList.toggle('d-none', !show);
                    const label = starting ? (statusSource === 'inactive' ? 'Spiel reaktivieren' : 'Spiel starten')
                        : id === 'setInactiveBtn' ? 'Spiel deaktivieren' : 'Spiel beenden';
                    if (button.textContent.trim() !== label && button.getAttribute('aria-busy') !== 'true'
                        && button.dataset.hostStartChecking !== '1' && !button.classList.contains('loading')) caption(button, label);
                }
            }
            const selected = root.querySelector('.host-question-selection-mode');
            const active = root.querySelector('#activeQuestion, #preparedQuestion');
            let screen = visible(active) ? (active.id === 'preparedQuestion' ? 'prepared' : 'question')
                : selected ? 'prepared' : 'overview';
            if (['buzzer', 'host_points'].includes(kind)) screen = 'board';
            if (root.dataset.hostScreen) screen = root.dataset.hostScreen;
            if (screen === 'overview' && selected) screen = 'prepared';
            if (visible(root.querySelector('#questionEndedStatus'))) screen = 'review';
            if (visible(root.querySelector('#showSolutionBtn, #endQuestionBtn[data-action="end-set"]'))
                || kind === 'sorting_ladder' && ['awaiting_reveal', 'revealed'].includes(window.adminGameMonitor?.revealState)) {
                screen = 'review';
            }
            if (kind === 'target') screen = root.querySelector('#target-game')?.dataset.phase === 'review'
                ? 'review' : visible(root.querySelector('#question-card')) ? 'question' : 'overview';
            if (primaryHeading && !['buzzer', 'host_points'].includes(kind)) {
                const heading = screen === 'overview' ? listLabels[kind] || 'Fragenliste'
                    : screen === 'review' ? 'Auswertung'
                    : kind === 'estimation' && screen === 'prepared' ? 'Ausgewählte Frage'
                    : ['sorting_ladder', 'wer_weiss_mehr', 'who'].includes(kind) ? 'Aktuelles Set'
                    : ['assign', 'target'].includes(kind) ? 'Aktuelle Aufgabe' : 'Aktuelle Frage';
                if (primaryHeading.textContent.trim() !== heading) caption(primaryHeading, heading);
            }
            primary?.classList.toggle('host-layout-list-panel', screen === 'overview' && !['buzzer', 'host_points'].includes(kind));
            if (participantCount) {
                const source = root.querySelector('#participantCount');
                const count = source?.textContent.trim() || String(
                    participants.querySelectorAll('.participant-item, #participantsBox > div:not(.text-muted), tbody tr:not(:has(td[colspan]))').length);
                if (participantCount.textContent !== count) participantCount.textContent = count;
            }
            if (leaderboard) {
                const label = leaderboard.dataset.lbVisible === '1' ? 'Rangliste ausblenden' : 'Rangliste einblenden';
                if (leaderboard.textContent.trim() !== label) caption(leaderboard, label);
            }
            const label = (kind === 'target' ? root.querySelector('#phase')?.textContent.trim() : '')
                || root.querySelector('#monitorPhaseLabel')?.textContent.trim()
                || {overview: 'Fragen- / Setübersicht', prepared: 'Frage vorbereitet', question: 'Aktuelle Frage', review: 'Auswertung', board: 'Aktuelle Runde'}[screen];
            if (stage.textContent !== label) stage.textContent = label;
            const source = root.querySelector('#questionProgress, #monitorPhaseProgress, #questionNumber, #hostRoundNumber');
            const text = root.dataset.hostProgress || source?.textContent.trim() || '';
            if (progress.textContent !== text) progress.textContent = text;
            root.dataset.hostLayoutScreen = screen;
            updateQuestionPhase?.(screen, statusSource);
            const focus = screen === 'review' && responses ? 'responses' : 'question';
            root.dataset.hostLayoutFocus = focus;
            // Remove only decorative heading/empty-state icons, never action icons.
            for (const icon of root.querySelectorAll('.question-panel > .card-header h5 svg, .question-panel > .card-header h5 i, .host-layout-responses > .card-header h5 svg, .host-layout-responses > .card-header h5 i, .host-layout-participants > .card-header svg, .host-layout-participants > .card-header i, .host-layout-list-panel > .card-header svg, .host-layout-list-panel > .card-header i, [data-bs-target="#questionBankModal"] svg, [data-bs-target="#questionBankModal"] i, .no-responses > svg, .no-responses > i')) icon.remove();
        }
        let queued = false;
        const observer = new MutationObserver(() => {
            if (queued) return;
            queued = true;
            queueMicrotask(() => { queued = false; refresh(); });
        });
        observer.observe(root, {subtree: true, childList: true, characterData: true,
            attributes: true, attributeFilter: ['class', 'style', 'hidden', 'data-host-screen', 'data-phase', 'data-host-game-status',
                'data-host-phase-text', 'data-host-round-text']});
        observer.observe(status, {subtree: true, childList: true, characterData: true, attributes: true, attributeFilter: ['class']});
        observer.observe(actions, {subtree: true, childList: true, characterData: true, attributes: true, attributeFilter: ['class']});
        observer.observe(document.body, {attributes: true, attributeFilter: ['data-host-game-status']});
        refresh();
    }
    document.addEventListener('DOMContentLoaded', () => {
        document.querySelectorAll('[data-host-layout]').forEach(mount);
        const quizClock = document.querySelector('.quiz-monitor-pilot #questionTimerWrapper');
        if (quizClock) mountQuestionClock(quizClock.parentElement, quizClock);
    }, {once: true});
})();
