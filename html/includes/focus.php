<?php
if (basename(__FILE__) === basename($_SERVER['SCRIPT_FILENAME'])) {
	include_once('functions.php');
	redirect("/index.php");
}

function DisplayFocus()
{
	global $pageHeaderTitle, $pageIcon, $pageHelp, $settings_array;

	$supported = getVariableOrDefault($settings_array, 'cameratype', '') === 'RPi';

	if ($supported) {
		echo addAsset([
			'/css/focus.css',
			'/js/focus.js'
		]);
	}
?>
	<div class="panel panel-allsky" id="focus-root">
		<div class="panel-heading clearfix">
			<span class="pull-left">
				<i class="<?php echo htmlspecialchars($pageIcon, ENT_QUOTES); ?>"></i>
				<?php echo htmlspecialchars($pageHeaderTitle, ENT_QUOTES); ?>
			</span>
			<?php if (!empty($pageHelp)) { doHelpLink($pageHelp); } ?>
		</div>
		<div class="panel-body">
<?php if (!$supported) { ?>
			<div class="alert alert-info">Focus mode only supports RPi cameras.</div>
<?php } else { ?>
			<p>
				<button type="button" class="btn btn-primary" id="focus-start" disabled>
					<i class="fa-solid fa-play"></i> Start focusing
				</button>
				<button type="button" class="btn btn-danger" id="focus-stop" disabled>
					<i class="fa-solid fa-stop"></i> Stop and resume Allsky
				</button>
				<span id="focus-status" role="status">Checking...</span>
			</p>
			<p class="text-muted">
				Allsky stops taking pictures while focus mode runs. Nothing is saved.
				It ends by itself after 30 minutes, or 2 minutes after this page is closed.
				Click the image to put the box on a star.
			</p>

			<div class="row">
				<div class="col-md-8">
					<div class="focus-preview" id="focus-preview">
						<img id="focus-image" alt="Camera preview" hidden>
						<div id="focus-box" hidden></div>
					</div>
				</div>
				<div class="col-md-4">
					<div class="focus-readings">
						<div>
							<span class="text-muted">Star size (HFD), smaller is better</span>
							<strong id="focus-hfd">-</strong>
							<span>Best: <span id="focus-hfd-best">-</span></span>
						</div>
						<div>
							<span class="text-muted">Sharpness (daytime), higher is better</span>
							<strong id="focus-sharpness">-</strong>
							<span>Best: <span id="focus-sharpness-best">-</span></span>
						</div>
					</div>
					<div id="focus-hint" class="text-warning">&nbsp;</div>
					<img id="focus-crop" alt="Contents of the box, enlarged" hidden>
					<canvas id="focus-chart" width="360" height="90" aria-label="History of the readings"></canvas>
					<div id="focus-info" class="text-muted">&nbsp;</div>

					<div class="form-group">
						<label for="focus-mode">Graph</label>
						<select class="form-control" id="focus-mode">
							<option value="hfd">Star size</option>
							<option value="sharpness">Sharpness</option>
						</select>
					</div>
					<div class="checkbox">
						<label><input type="checkbox" id="focus-auto" checked> Automatic exposure</label>
					</div>
					<div class="form-group">
						<label for="focus-exposure">Exposure: <span id="focus-exposure-value"></span></label>
						<input type="range" id="focus-exposure" min="0" max="1000" value="600" disabled>
					</div>
					<div class="form-group">
						<label for="focus-gain">Gain: <span id="focus-gain-value"></span></label>
						<input type="range" id="focus-gain" min="1" max="22" step="0.5" value="8" disabled>
					</div>
					<div class="form-group">
						<label for="focus-size">Box size</label>
						<select class="form-control" id="focus-size">
							<option value="50">50 pixels</option>
							<option value="100" selected>100 pixels</option>
							<option value="200">200 pixels</option>
							<option value="400">400 pixels</option>
						</select>
					</div>
					<div class="checkbox">
						<label><input type="checkbox" id="focus-follow" checked> Keep the box on the star</label>
					</div>
					<button type="button" class="btn btn-default" id="focus-reset">Reset best and graph</button>
				</div>
			</div>
<?php } ?>
		</div>
	</div>
<?php
}
?>
