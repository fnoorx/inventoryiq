from mobile_app.rehearsal_fakes import RehearsalWorkbook


HEADER = ['Inventory ID', 'Location', 'Purchase Date', 'Status', 'Item Type',
          'Style Code', 'Product Name', 'Size', 'Price Paid', 'Total Cost']


def test_only_new_append_fills_total_and_preserves_other_blank_costs(tmp_path):
    existing = ['INV-000001', 'Shelf', '', 'Pending', '', '', '', '', '100.00', '']
    book = RehearsalWorkbook.create(tmp_path / 'sheet.json', sales_rows=[HEADER, existing],
                                   other_rows=[['Other']], hold_rows=[['Hold']])
    book.sales.batch_update([{'range': 'D2', 'values': [['Inventory']]}])
    assert book.sales.get_all_values()[1][9] == ''
    book.sales.batch_update([{'range': 'A3', 'values': [['INV-000002']]},
                             {'range': 'I3', 'values': [['100.00']]}])
    rows = RehearsalWorkbook(book.path).sales.get_all_values()
    assert rows[1][9] == ''
    assert rows[2][9] == '113.00'


def test_manual_cost_and_idless_evidence_are_not_changed(tmp_path):
    evidence = ['', 'Existing evidence', '', '', '', '', '', '', '100.00', '']
    book = RehearsalWorkbook.create(tmp_path / 'sheet.json', sales_rows=[HEADER, evidence],
                                   other_rows=[['Other']], hold_rows=[['Hold']])
    book.sales.batch_update([{'range': 'A2', 'values': [['INV-000001']]},
                             {'range': 'I2', 'values': [['100.00']]},
                             {'range': 'A3', 'values': [['INV-000002']]},
                             {'range': 'I3:J3', 'values': [['100.00', '105.00']]}])
    rows = RehearsalWorkbook(book.path).sales.get_all_values()
    assert rows[1][9] == ''
    assert rows[2][9] == '105.00'


def test_explicit_blank_total_is_not_filled(tmp_path):
    book = RehearsalWorkbook.create(tmp_path / 'sheet.json', sales_rows=[HEADER],
                                   other_rows=[['Other']], hold_rows=[['Hold']])
    book.sales.batch_update([{'range': 'A2', 'values': [['INV-000001']]},
                             {'range': 'I2:J2', 'values': [['100.00', '']]}])
    assert book.sales.get_all_values()[1][9] == ''
