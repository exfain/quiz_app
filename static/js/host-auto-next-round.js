(function () {
    'use strict';

    window.bindHostAutoNextRound = function (scope, onChange) {
        const setting = document.getElementById('autoNextRoundSetting');
        const checkbox = document.getElementById('autoNextRound');
        const storageKey = 'host-auto-next-round:' + location.pathname + ':' + scope;
        let setKey = '';

        checkbox?.addEventListener('change', () => {
            try {
                if (checkbox.checked) sessionStorage.setItem(storageKey, setKey);
                else sessionStorage.removeItem(storageKey);
            } catch (_) {
                // The setting still works in this page if browser storage is unavailable.
            }
            onChange?.();
        });

        return {
            showForSet(key) {
                if (!setting || !checkbox) return;
                if (key !== setKey) {
                    setKey = key;
                    checkbox.checked = false;
                    try {
                        checkbox.checked = !!key && sessionStorage.getItem(storageKey) === key;
                    } catch (_) {
                        // Keep manual advancement as the default.
                    }
                }
                setting.hidden = !key;
            },
            enabled() {
                return !!setKey && checkbox?.checked === true;
            },
        };
    };
}());
