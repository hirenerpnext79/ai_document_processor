from frappe.model.document import Document


class HnsAIDocument(Document):
    def validate(self):
        if not self.document_type:
            self.document_type = "PDF"
