from io import BytesIO
from zipfile import ZipFile

from app import onboarding_inventory as inventory
from app.onboarding_uploads import FORMATS


def test_workbook_uses_first_visible_sheet_and_flags_formulas():
    workbook = BytesIO()
    with ZipFile(workbook, "w") as archive:
        archive.writestr("xl/workbook.xml", """
            <workbook xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
              <workbookPr date1904="1"/>
              <sheets><sheet name="Hidden" state="hidden" r:id="rId1"/><sheet name="Inventory" r:id="rId2"/></sheets>
            </workbook>""")
        archive.writestr("xl/_rels/workbook.xml.rels", """
            <Relationships><Relationship Id="rId2" Type="office/worksheet" Target="/xl/worksheets/sheet2.xml"/></Relationships>
            """)
        archive.writestr("xl/sharedStrings.xml", """
            <sst><si><t>Property Reference</t></si><si><r><t>P-</t></r><r><t>101</t></r></si></sst>
            """)
        archive.writestr("xl/worksheets/sheet2.xml", """
            <worksheet><sheetData>
              <row r="3">
                <c r="A3" t="s"><v>0</v></c>
                <c r="B3" t="inlineStr"><is><t>Area</t></is></c>
                <c r="C3" t="inlineStr"><is><t>Property Type</t></is></c>
                <c r="D3" t="inlineStr"><is><t>Purpose</t></is></c>
                <c r="E3" t="inlineStr"><is><t>Status</t></is></c>
                <c r="F3" t="inlineStr"><is><t>Price PKR</t></is></c>
                <c r="G3" t="inlineStr"><is><t>Size</t></is></c>
                <c r="H3" t="inlineStr"><is><t>Size Unit</t></is></c>
              </row>
              <row r="7"><c r="A7" t="s"><v>1</v></c><c r="F7"><f>2*5</f><v>10</v></c></row>
            </sheetData></worksheet>
            """)
    rows, offset = inventory.input_rows(workbook.getvalue(), FORMATS["inventory"][".xlsx"])
    number, values, errors = rows[0]
    assert number == 7
    assert values["property_reference"] == "P-101" and values["asking_price_pkr"] == "10"
    assert errors == ["Replace formulas and Excel errors with values."]
    assert inventory.confirmation_date("1", offset) == "1904-01-02"
