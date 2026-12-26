"use strict";

$(function () {
	const URL = 'includes/focusutil.php?request=';
	const HISTORY = 120;

	let running = false;
	let session = 0;		// changes whenever a frame loop should end
	let newBox = null;		// box position chosen by the user, not yet sent
	let gainSet = false;	// whether the slider has the camera's gain range
	let history = { hfd: [], sharpness: [] };
	let best = { hfd: null, sharpness: null };

	// The slider is logarithmic, from 0.1 ms to 10 s.
	const exposureMs = () => Math.pow(10, $('#focus-exposure').val() / 200 - 1);

	function showControlValues() {
		const ms = exposureMs();
		const rounded = value => Number(value.toPrecision(2));
		$('#focus-exposure-value').text(ms < 1000 ? `${rounded(ms)} ms` : `${rounded(ms / 1000)} s`);
		$('#focus-gain-value').text($('#focus-gain').val());
		$('#focus-exposure, #focus-gain').prop('disabled', $('#focus-auto').prop('checked'));
	}

	function setRunning(value, text) {
		running = value;
		$('#focus-start').prop('disabled', value);
		$('#focus-stop').prop('disabled', !value);
		$('#focus-status').text(text);
	}

	function resetReadings() {
		history = { hfd: [], sharpness: [] };
		best = { hfd: null, sharpness: null };
		$('#focus-hfd-best, #focus-sharpness-best').text('-');
		drawChart();
	}

	function addReading(name, value, isBetter) {
		$(`#focus-${name}`).text(value === null ? '-' : value.toFixed(2));
		history[name].push(value);
		if (history[name].length > HISTORY) {
			history[name].shift();
		}
		if (value !== null && (best[name] === null || isBetter(value, best[name]))) {
			best[name] = value;
			$(`#focus-${name}-best`).text(value.toFixed(2));
		}
	}

	function drawChart() {
		const canvas = document.getElementById('focus-chart');
		const context = canvas.getContext('2d');
		const values = history[$('#focus-mode').val()];
		const known = values.filter(value => value !== null);
		context.clearRect(0, 0, canvas.width, canvas.height);
		if (known.length === 0) {
			return;
		}

		const low = Math.min(...known);
		const span = Math.max(...known) - low || 1;
		context.strokeStyle = '#2a9fd6';
		context.lineWidth = 2;
		context.beginPath();
		let drawing = false;
		values.forEach((value, index) => {
			if (value === null) {
				drawing = false;
				return;
			}
			const x = index * canvas.width / (HISTORY - 1);
			const y = canvas.height - 5 - (value - low) / span * (canvas.height - 10);
			if (drawing) {
				context.lineTo(x, y);
			} else {
				context.moveTo(x, y);
				drawing = true;
			}
		});
		context.stroke();
	}

	function showFrame(frame) {
		if (!gainSet) {
			gainSet = true;
			// Set the range before the value so the value isn't clipped to the old range.
			$('#focus-gain')
				.attr({ min: frame.gain_min, max: frame.gain_max, step: frame.gain_max > 50 ? 1 : 0.5 })
				.val(frame.gain_default);
			showControlValues();
		}

		$('#focus-image').attr('src', `data:image/jpeg;base64,${frame.preview}`).prop('hidden', false);
		$('#focus-crop').attr('src', `data:image/png;base64,${frame.crop}`).prop('hidden', false);
		$('#focus-box').prop('hidden', false).css({
			left: `${frame.box.x * 100}%`,
			top: `${frame.box.y * 100}%`,
			width: `${frame.box.width * 100}%`,
			height: `${frame.box.height * 100}%`
		});

		addReading('hfd', frame.hfd, (a, b) => a < b);
		addReading('sharpness', frame.sharpness, (a, b) => a > b);
		drawChart();

		let hint = ' ';
		if (frame.saturated) {
			hint = 'The star is overexposed; reduce exposure or gain.';
		} else if (frame.state === 'edge') {
			hint = 'The star is cut off by the box.';
		} else if (frame.state === 'none') {
			hint = 'No star found in the box.';
		}
		$('#focus-hint').text(hint);

		const minutes = Math.max(0, Math.ceil(frame.remaining / 60));
		$('#focus-info').text(`Frame ${frame.sequence}, ${frame.exposure_ms} ms, gain ${frame.gain}, ` +
			`peak ${frame.peak}/255, ${minutes} min left`);
		$('#focus-status').text('Running. Allsky is paused.');
	}

	function requestData() {
		const data = {
			auto: $('#focus-auto').prop('checked') ? 1 : 0,
			follow: $('#focus-follow').prop('checked') ? 1 : 0,
			exposure_ms: exposureMs(),
			gain: $('#focus-gain').val(),
			box_size: $('#focus-size').val()
		};
		if (newBox !== null) {
			Object.assign(data, newBox);
			newBox = null;
		}
		return data;
	}

	// Ask for the next frame as soon as the last one is shown.
	function nextFrame(mySession) {
		if (mySession !== session) {
			return;
		}

		$.ajax({ url: `${URL}Frame`, method: 'POST', data: requestData(), dataType: 'json', timeout: 40000 })
			.done(frame => {
				if (mySession !== session) {
					return;
				}
				if (frame.error) {
					$('#focus-status').text(frame.message);
					setTimeout(() => nextFrame(mySession), 1000);
					return;
				}
				showFrame(frame);
				// Check less often when nobody is looking, but stay alive.
				setTimeout(() => nextFrame(mySession), document.hidden ? 5000 : 0);
			})
			.fail(() => setTimeout(() => checkStatus(mySession), 1000));
	}

	// Find out whether the service is starting, running, or gone.
	function checkStatus(mySession) {
		$.getJSON(`${URL}Status`)
			.done(status => {
				if (mySession !== session) {
					return;
				}
				if (status.state === 'active' || status.state === 'activating') {
					setRunning(true, 'Starting the camera...');
					nextFrame(mySession);
				} else if (status.state === 'failed') {
					setRunning(false, `Focus mode failed. ${status.message}`);
				} else {
					setRunning(false, 'Not running.');
				}
			})
			.fail(() => setTimeout(() => checkStatus(mySession), 3000));
	}

	function control(action, pending) {
		session++;
		$('#focus-start, #focus-stop').prop('disabled', true);
		$('#focus-status').text(pending);
		const mySession = session;
		$.ajax({ url: `${URL}${action}`, method: 'POST', dataType: 'json' })
			.done(() => checkStatus(mySession))
			.fail(xhr => setRunning(running, xhr.responseJSON?.message ?? `Unable to ${action.toLowerCase()} focus mode.`));
	}

	$('#focus-start').on('click', () => {
		resetReadings();
		control('Start', 'Pausing Allsky...');
	});
	$('#focus-stop').on('click', () => control('Stop', 'Stopping...'));
	$('#focus-reset').on('click', resetReadings);
	$('#focus-mode').on('change', drawChart);
	$('#focus-auto, #focus-exposure, #focus-gain').on('input change', showControlValues);
	$('#focus-size').on('change', resetReadings);

	$('#focus-image').on('click', function (event) {
		const area = this.getBoundingClientRect();
		newBox = {
			box_x: (event.clientX - area.left) / area.width,
			box_y: (event.clientY - area.top) / area.height
		};
		resetReadings();
	});

	showControlValues();
	checkStatus(session);
});
