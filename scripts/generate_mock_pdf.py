import os
from reportlab.lib.pagesizes import letter
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib import colors

def generate_financial_pdf(filename, pages=600):
    os.makedirs(os.path.dirname(filename), exist_ok=True)
    doc = SimpleDocTemplate(filename, pagesize=letter)
    styles = getSampleStyleSheet()
    
    # Custom styles
    header_style = ParagraphStyle(
        'Header',
        parent=styles['Heading1'],
        fontSize=16,
        spaceAfter=14,
        textColor=colors.darkblue
    )
    
    story = []
    
    # Title Page
    story.append(Paragraph("Annual Financial Report 2025", styles['Title']))
    story.append(Spacer(1, 200))
    story.append(Paragraph("Confidential & Proprietary", styles['Normal']))
    
    # Table data template
    data = [
        ['Category', 'Q1', 'Q2', 'Q3', 'Q4', 'Total'],
        ['Product Sales', '120,000', '135,000', '110,000', '150,000', '515,000'],
        ['Services', '45,000', '48,000', '42,000', '52,000', '187,000'],
        ['Other Income', '5,000', '5,500', '4,800', '6,000', '21,300'],
        ['Total Revenue', '170,000', '188,500', '156,800', '208,000', '723,300'],
        ['Total Expenses', '100,000', '110,000', '95,000', '120,000', '425,000']
    ]
    
    t_style = TableStyle([
        ('BACKGROUND', (0,0), (-1,0), colors.grey),
        ('TEXTCOLOR', (0,0), (-1,0), colors.whitesmoke),
        ('ALIGN', (0,0), (-1,-1), 'CENTER'),
        ('FONTNAME', (0,0), (-1,0), 'Helvetica-Bold'),
        ('BOTTOMPADDING', (0,0), (-1,0), 12),
        ('BACKGROUND', (0,1), (-1,-1), colors.beige),
        ('GRID', (0,0), (-1,-1), 1, colors.black),
    ])
    
    # Generate pages
    for i in range(pages):
        # Insert specific section headers at certain intervals to test hierarchical chunking
        if i == 5:
            story.append(Paragraph("INCOME STATEMENT", header_style))
        elif i == 150:
            story.append(Paragraph("BALANCE SHEET", header_style))
        elif i == 300:
            story.append(Paragraph("CASH FLOW", header_style))
        elif i == 450:
            story.append(Paragraph("NOTES TO CONSOLIDATED FINANCIAL STATEMENTS", header_style))
        
        story.append(Paragraph(f"Financial Summary - Page {i+1}", styles['Heading2']))
        story.append(Spacer(1, 12))
        
        # Add some boilerplate text
        text = (
            "This section outlines the financial performance metrics for the respective period. "
            "All figures are reported in USD and have been audited according to standard accounting principles. "
            "Revenue recognized during this period reflects overall market conditions and strategic sales initiatives."
        ) * 5
        story.append(Paragraph(text, styles['Normal']))
        story.append(Spacer(1, 12))
        
        # Add a table
        t = Table(data)
        t.setStyle(t_style)
        story.append(t)
        
        story.append(Spacer(1, 24))

    doc.build(story)
    print(f"Successfully generated {filename} with {pages} pages.")

if __name__ == "__main__":
    generate_financial_pdf("tests/data/mock_600_page.pdf", pages=600)
