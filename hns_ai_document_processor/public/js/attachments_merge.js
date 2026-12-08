frappe.provide("frappe.ui.form");

(() => {
	const BaseAttachments = frappe.ui.form.Attachments;
	if (!BaseAttachments) return;

	const IMAGE_FILE_TYPES = new Set([
		"png",
		"jpg",
		"jpeg",
		"webp",
		"bmp",
		"tiff",
		"tif",
		"jfif",
		"gif",
	]);
	const IMAGE_EXT_REGEX = /\.(png|jpe?g|webp|bmp|tiff?|jfif|gif)(?:[?#].*)?$/i;

	function is_image_attachment(attachment) {
		if (!attachment || attachment.is_folder) return false;
		const file_type = (attachment.file_type || "").trim().toLowerCase();
		if (file_type && IMAGE_FILE_TYPES.has(file_type)) {
			return true;
		}
		return (
			IMAGE_EXT_REGEX.test(attachment.file_name || "") ||
			IMAGE_EXT_REGEX.test(attachment.file_url || "")
		);
	}

	frappe.ui.form.Attachments = class AiDocMergeAttachments extends BaseAttachments {
		refresh() {
			super.refresh();
			this.refresh_merge_images_button();
		}

		refresh_merge_images_button() {
			this.parent.find(".merge-images-action").remove();

			if (!this.frm || this.frm.doc.__islocal || !this.frm.docname || !this.frm.has_perm("write")) {
				return;
			}

			const attachments = this.get_attachments();
			if (!attachments || attachments.length < 2) {
				return;
			}

			const image_candidates = attachments.filter(is_image_attachment);
			if (image_candidates.length < 2) {
				return;
			}

			this._merge_check_seq = (this._merge_check_seq || 0) + 1;
			const current_seq = this._merge_check_seq;

			frappe.call({
				method: "hns_ai_document_processor.merge_pdf.get_mergeable_image_attachments",
				args: {
					doctype: this.frm.doctype,
					docname: this.frm.docname,
				},
				callback: (r) => {
					if (current_seq !== this._merge_check_seq || !this.parent) {
						return;
					}
					this.parent.find(".merge-images-action").remove();
					if (r.message && r.message.can_merge) {
						this.render_merge_images_button(r.message.count);
					}
				},
			});
		}

		render_merge_images_button(image_count) {
			const count = cint(image_count);
			const label = __("Merge Images to PDF");
			const full_label = __("Merge Images to PDF ({0})", [count]);
			const $row = $(`
				<li class="merge-images-action">
					<button
						type="button"
						class="btn merge-images-btn"
						title="${frappe.utils.escape_html(full_label)}"
						aria-label="${frappe.utils.escape_html(full_label)}">
						<svg class="merge-images-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
							<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"></path>
							<polyline points="14 2 14 8 20 8"></polyline>
							<line x1="9" y1="15" x2="15" y2="15"></line>
							<line x1="12" y1="12" x2="12" y2="18"></line>
						</svg>
						<span class="merge-images-label">${frappe.utils.escape_html(label)}</span>
						<span class="merge-images-count">${count}</span>
					</button>
				</li>
			`);

			$row.find(".merge-images-btn").on("click", (e) => {
				e.preventDefault();
				this.merge_images_to_pdf($(e.currentTarget));
			});

			const $show_all_btn = this.parent.find(".show-all-btn");
			if ($show_all_btn.length) {
				$row.insertBefore($show_all_btn);
			} else {
				this.parent.append($row);
			}
		}

		merge_images_to_pdf($btn) {
			$btn.prop("disabled", true);

			frappe.call({
				method: "hns_ai_document_processor.merge_pdf.merge_image_attachments_to_pdf",
				args: {
					doctype: this.frm.doctype,
					docname: this.frm.docname,
				},
				freeze: true,
				freeze_message: __("Merging images into PDF..."),
				callback: (r) => {
					$btn.prop("disabled", false);
					if (!r.exc && r.message && r.message.status === "Success") {
						frappe.show_alert({
							message: __("Merged {0} images into {1}", [
								r.message.merged_count,
								r.message.file_name,
							]),
							indicator: "green",
						});
						this.frm.sidebar.reload_docinfo();
					}
				},
				error: () => {
					$btn.prop("disabled", false);
				},
			});
		}
	};
})();
