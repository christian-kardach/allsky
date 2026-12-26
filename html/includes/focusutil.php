<?php
declare(strict_types=1);

include_once('functions.php');
initialize_variables();		// sets some variables
include_once('authenticate.php');
include_once('utilbase.php');

/**
 * AJAX API of the Focus page.  It starts and stops allskyfocus.service and passes
 * frame requests to it.  Frames stay in memory; nothing is saved.
 */
class FOCUSUTIL extends UTILBASE
{
	private const SERVICE = 'allskyfocus';
	private const SERVICE_FILE = '/etc/systemd/system/allskyfocus.service';
	private const SOCKET = 'unix:///run/allskyfocus/focus.sock';

	protected function getRoutes(): array
	{
		return [
			'Status' => ['get'],
			'Start' => ['post'],
			'Stop' => ['post'],
			'Frame' => ['post'],
		];
	}

	private function serviceState(): string
	{
		$result = $this->runProcess(['systemctl', 'is-active', self::SERVICE]);
		return trim($result['message']);
	}

	public function getStatus(): void
	{
		$state = $this->serviceState();
		$message = '';
		if ($state === 'failed') {
			$log = $this->runProcess(['sudo', 'journalctl', '-u', self::SERVICE, '-n', '30', '-o', 'cat']);
			if (preg_match_all('/^.*(?:ERROR|Error).*$/m', $log['message'], $errors)) {
				$message = end($errors[0]);
			}
		}
		$this->sendResponse(['state' => $state, 'message' => $message]);
	}

	public function postStart(): void
	{
		global $settings_array;

		if (getVariableOrDefault($settings_array, 'cameratype', '') !== 'RPi') {
			$this->send400('Focus mode only supports RPi cameras.');
		}
		if (!file_exists(self::SERVICE_FILE)) {
			$this->send500("The focus mode service isn't installed. Re-run the Allsky installation.");
		}

		$this->runProcess(['sudo', 'systemctl', 'reset-failed', self::SERVICE]);
		$result = $this->runProcess(['sudo', 'systemctl', 'start', '--no-block', self::SERVICE]);
		if ($result['error']) {
			$this->send500('Unable to start focus mode: ' . $result['message']);
		}
		$this->sendResponse(['ok' => true]);
	}

	public function postStop(): void
	{
		$result = $this->runProcess(['sudo', 'systemctl', 'stop', self::SERVICE]);
		if ($result['error']) {
			$this->send500('Unable to stop focus mode: ' . $result['message']);
		}
		$this->sendResponse(['ok' => true]);
	}

	public function postFrame(): void
	{
		// A frame can take several seconds; don't make the user's other requests wait for it.
		session_write_close();

		$params = [
			'auto' => ($_POST['auto'] ?? '1') === '1',
			'follow' => ($_POST['follow'] ?? '0') === '1',
		];
		foreach (['exposure_ms', 'gain', 'box_x', 'box_y', 'box_size'] as $name) {
			$value = $_POST[$name] ?? null;
			if (is_numeric($value)) {
				$params[$name] = (float) $value;
			}
		}

		$socket = @stream_socket_client(self::SOCKET, $errorNumber, $errorMessage, 2);
		if ($socket === false) {
			$this->sendHTTPResponse('Focus mode is not ready.', 503);
		}
		stream_set_timeout($socket, 30);
		fwrite($socket, json_encode($params) . "\n");
		$reply = stream_get_contents($socket);
		fclose($socket);

		if ($reply === false || $reply === '') {
			$this->sendHTTPResponse('No reply from the camera.', 503);
		}
		$this->sendResponse($reply);
	}
}

(new FOCUSUTIL())->run();
